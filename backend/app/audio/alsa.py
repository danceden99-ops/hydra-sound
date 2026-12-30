"""ALSA device discovery, hardware mixer probing, and stream format inspection."""

from __future__ import annotations

import re
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path


@dataclass
class AudioDevice:
    id: str
    card: int
    device: int
    name: str
    description: str
    device_type: str  # "usb", "hdmi", "analog", "other"
    mixers: list[str]


@dataclass
class ActiveAlsaFormat:
    format: str | None = None
    rate: int | None = None
    channels: int | None = None
    bit_depth: int | None = None


_APLAY_LINE_RE = re.compile(
    r"^card\s+(\d+):\s+([^\[]+)\[([^\]]+)\],\s+device\s+(\d+):\s+([^\[]+)\[([^\]]+)\]"
)


def _is_sysfs_usb_card(card_num: int | None) -> bool:
    if card_num is None:
        return False
    if Path(f"/proc/asound/card{card_num}/usbid").exists():
        return True
    try:
        resolved = Path(f"/sys/class/sound/card{card_num}/device").resolve()
        return "/usb" in str(resolved).lower()
    except Exception:
        return False


def _classify_device(
    card_id: str, card_name: str, dev_name: str, card_num: int | None = None
) -> str:
    combined = f"{card_id} {card_name} {dev_name}".lower()
    if "hdmi" in combined or "vc4" in combined:
        return "hdmi"
    if _is_sysfs_usb_card(card_num):
        return "usb"
    if ("usb" in combined or "dac" in combined or "audio" in card_id.lower()) and (
        "headphones" not in combined and "bcm2835" not in combined
    ):
        return "usb"
    if "headphones" in combined or "bcm2835" in combined or "analog" in combined:
        return "analog"
    return "other"


def resolve_card_id(card: str) -> str:
    """Resolve numeric ALSA card index (e.g. '1') to card ID (e.g. 'vc4hdmi0')."""
    proc_id = Path(f"/proc/asound/card{card}/id")
    try:
        if proc_id.exists():
            val = proc_id.read_text(encoding="utf-8").strip()
            if val:
                return val
    except Exception:
        pass
    return card


def format_named_alsa_device(alsa_device: str, is_hdmi: bool = False) -> str:
    """Convert `hw:X,Y` to `hdmi:CARD=<id>,DEV=Y` (HDMI) or `hw:CARD=<id>,DEV=Y`."""
    if "loopback" in alsa_device.lower() or not alsa_device.startswith("hw:"):
        return alsa_device
    parts = alsa_device.split(":", 1)[1].split(",")
    if len(parts) != 2:
        return alsa_device
    card_id = resolve_card_id(parts[0].strip())
    dev = parts[1].strip()
    if is_hdmi:
        return f"hdmi:CARD={card_id},DEV={dev}"
    return f"hw:CARD={card_id},DEV={dev}"


def plug_wrap_device(device: str) -> str:
    """Wrap an ALSA device in `plug` so format/channel count are converted only if needed."""
    if device.startswith(("plug:", "plughw:")):
        return device
    return f"plug:'{device}'"


def list_mixers(card: int) -> list[str]:
    """Return available simple ALSA mixer controls for a card."""
    try:
        res = subprocess.run(
            ["amixer", "-c", str(card), "scontrols"],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        if res.returncode != 0:
            return []
        mixers: list[str] = []
        for line in res.stdout.splitlines():
            m = re.search(r"Simple mixer control '([^']+)'", line)
            if m:
                mixers.append(m.group(1))
        return mixers
    except Exception:
        return []


def list_audio_devices() -> list[AudioDevice]:
    """Enumerate ALSA playback devices via `aplay -l`, excluding Loopback."""
    try:
        res = subprocess.run(
            ["aplay", "-l"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if res.returncode != 0:
            return _fallback_devices()
    except Exception:
        return _fallback_devices()

    devices: list[AudioDevice] = []
    for line in res.stdout.splitlines():
        m = _APLAY_LINE_RE.match(line.strip())
        if not m:
            continue
        card = int(m.group(1))
        card_id = m.group(2).strip()
        card_name = m.group(3).strip()
        dev = int(m.group(4))
        dev_name = m.group(6).strip()

        if "loopback" in card_id.lower() or "loopback" in card_name.lower():
            continue

        devices.append(
            AudioDevice(
                id=f"hw:{card},{dev}",
                card=card,
                device=dev,
                name=card_name,
                description=f"{card_name} — {dev_name} (hw:{card},{dev})",
                device_type=_classify_device(card_id, card_name, dev_name, card_num=card),
                mixers=list_mixers(card),
            )
        )
    return devices or _fallback_devices()


_USB_CACHE: dict[str, tuple[float, bool]] = {}


def invalidate_usb_cache() -> None:
    """Clear the cached USB device classification and format maps (e.g. after hotplug)."""
    _USB_CACHE.clear()
    _FORMAT_CACHE.clear()
    _SUPPORTED_FORMATS_CACHE.clear()


def get_usb_device_identity(card: str | int) -> tuple[str, str]:
    """Return (alsa_card_id, usb_serial) for a given ALSA card index."""
    card_str = str(card).strip()
    alsa_card_id = resolve_card_id(card_str)
    if alsa_card_id == card_str:
        alsa_card_id = ""
    usb_serial = ""
    sys_card = Path(f"/sys/class/sound/card{card_str}/device")
    try:
        resolved = sys_card.resolve()
        for parent in [resolved, *resolved.parents]:
            # A root hub (usb1, usb2...) is the computer's own USB socket, not the DAC: its
            # "serial" is the controller's name, shared by everything plugged into it.
            if re.fullmatch(r"usb\d*", parent.name) or parent == Path("/sys"):
                break
            serial_path = parent / "serial"
            if serial_path.is_file():
                usb_serial = serial_path.read_text(encoding="utf-8").strip()
                break
    except Exception:
        pass
    return alsa_card_id, usb_serial


def find_device_by_identity(
    alsa_card_id: str = "",
    usb_serial: str = "",
    device_name: str = "",
    preferred_dev: int = 0,
) -> str | None:
    """Locate current `hw:X,Y` for a DAC using stable USB serial, card ID, or name."""
    devices = list_audio_devices()
    if usb_serial:
        for dev in devices:
            _, ser = get_usb_device_identity(dev.card)
            if ser and ser == usb_serial and dev.device == preferred_dev:
                return dev.id
        for dev in devices:
            _, ser = get_usb_device_identity(dev.card)
            if ser and ser == usb_serial:
                return dev.id
    if alsa_card_id:
        for dev in devices:
            if resolve_card_id(str(dev.card)) == alsa_card_id and dev.device == preferred_dev:
                return dev.id
        for dev in devices:
            if resolve_card_id(str(dev.card)) == alsa_card_id:
                return dev.id
    if device_name:
        for dev in devices:
            if dev.name == device_name and dev.device == preferred_dev:
                return dev.id
    return None


def is_usb_audio_device(device_id: str, device_name: str = "") -> bool:
    """Return True if the selected ALSA output is a USB audio device (cached 10s)."""
    now = time.monotonic()
    cached = _USB_CACHE.get(device_id)
    if cached and now - cached[0] < 10.0:
        return cached[1]
    result = "usb" in device_name.lower()
    for dev in list_audio_devices():
        if dev.id == device_id:
            result = dev.device_type == "usb"
            break
    _USB_CACHE[device_id] = (now, result)
    return result


def _fallback_devices() -> list[AudioDevice]:
    """Fallback list when running outside a Linux ALSA host (e.g. dev/test)."""
    return [
        AudioDevice(
            id="hw:0,0",
            card=0,
            device=0,
            name="Default ALSA Device",
            description="Default ALSA Device (hw:0,0)",
            device_type="other",
            mixers=["PCM"],
        )
    ]


def probe_active_hw_params(device_id: str) -> ActiveAlsaFormat:
    """Read `/proc/asound/cardX/pcmYp/sub0/hw_params` for live outgoing format."""
    m = re.match(r"^(?:hw|plughw):(\d+),(\d+)$", device_id)
    if not m:
        return ActiveAlsaFormat()
    card, dev = m.group(1), m.group(2)
    hw_params = Path(f"/proc/asound/card{card}/pcm{dev}p/sub0/hw_params")
    if not hw_params.exists():
        return ActiveAlsaFormat()
    try:
        content = hw_params.read_text(encoding="utf-8")
        if "closed" in content:
            return ActiveAlsaFormat()
        fmt = None
        rate = None
        channels = None
        for line in content.splitlines():
            if line.startswith("format:"):
                fmt = line.split(":", 1)[1].strip()
            elif line.startswith("rate:"):
                rate_str = line.split(":", 1)[1].strip().split()[0]
                rate = int(rate_str)
            elif line.startswith("channels:"):
                channels = int(line.split(":", 1)[1].strip())
        bit_depth = _format_to_bits(fmt)
        return ActiveAlsaFormat(
            format=fmt, rate=rate, channels=channels, bit_depth=bit_depth
        )
    except Exception:
        return ActiveAlsaFormat()


def _format_to_bits(fmt: str | None) -> int | None:
    if not fmt:
        return None
    for bits in (32, 24, 16):
        if str(bits) in fmt:
            return bits
    if "FLOAT_LE" in fmt:
        return 32
    if "DSD" in fmt:
        return 1
    return None


_STANDARD_RATES = (44100, 48000, 88200, 96000, 176400, 192000, 352800, 384000)


def parse_playback_capabilities(hw_dump: str, usb_stream: str) -> dict:
    """Extract structured supported rates, bit depths, and recommended settings."""
    playback_stream = _extract_stream0_playback_section(usb_stream) if usb_stream else ""
    combined = (playback_stream or "") + "\n" + (hw_dump or "")

    bit_depths: list[int] = []
    if "S16_LE" in combined:
        bit_depths.append(16)
    if any(tok in combined for tok in ("S24_3LE", "S24_3_LE", "S24_LE")):
        bit_depths.append(24)
    if "S32_LE" in combined or "FLOAT_LE" in combined:
        bit_depths.append(32)

    rates_set: set[int] = set()
    for line in combined.splitlines():
        s = line.strip()
        if s.startswith("Rates:"):
            for tok in re.findall(r"\d+", s):
                val = int(tok)
                if val in _STANDARD_RATES:
                    rates_set.add(val)
        elif s.startswith("RATE:"):
            bracket = re.search(r"\[(\d+)\s+(\d+)\]", s)
            if bracket:
                lo, hi = int(bracket.group(1)), int(bracket.group(2))
                for r in _STANDARD_RATES:
                    if lo <= r <= hi:
                        rates_set.add(r)
            else:
                for tok in re.findall(r"\d+", s):
                    val = int(tok)
                    if val in _STANDARD_RATES:
                        rates_set.add(val)

    supported_rates = sorted(rates_set)
    rec_bits = max(bit_depths) if bit_depths else None
    rec_rate = None
    if supported_rates:
        sweet_spot = [r for r in supported_rates if r <= 192000]
        rec_rate = max(sweet_spot) if sweet_spot else max(supported_rates)

    return {
        "supported_rates": supported_rates,
        "supported_bit_depths": bit_depths,
        "recommended_rate": rec_rate,
        "recommended_bit_depth": rec_bits,
    }


def parse_playback_altsets(stream0_text: str) -> list[tuple[int, set[int]]]:
    """(channels, sample rates) for each playback mode in a USB device's stream0."""
    modes: list[tuple[int, set[int]]] = []
    channels = 0
    in_playback = False
    for line in (stream0_text or "").splitlines():
        s = line.strip()
        if s in ("Playback:", "Capture:"):
            in_playback = s == "Playback:"
        elif in_playback and s.startswith("Channels:"):
            found = re.search(r"\d+", s)
            channels = int(found.group()) if found else 0
        elif in_playback and s.startswith("Rates:") and channels:
            nums = [int(n) for n in re.findall(r"\d+", s)]
            if "continuous" in s and len(nums) >= 2:
                rates = {r for r in _STANDARD_RATES if nums[0] <= r <= nums[1]}
            else:
                rates = set(nums)
            modes.append((channels, rates))
            channels = 0
    return modes


def probe_playback_device(device_id: str, proc: Path = Path("/proc/asound")) -> tuple[bool, list[tuple[int, set[int]]]]:
    """(present, playback modes) for an ALSA hardware device; modes are empty when unknown (not USB)."""
    m = re.match(r"^(?:plug)?hw:(?:CARD=)?([^,]+)", device_id.strip())
    if not m or not proc.exists():
        return True, []
    card = m.group(1)
    folder = proc / (f"card{card}" if card.isdigit() else card)
    if not folder.exists():
        return False, []
    try:
        return True, parse_playback_altsets((folder / "stream0").read_text(encoding="utf-8"))
    except OSError:
        return True, []


def get_device_capabilities(device_id: str) -> dict:
    """Inspect ALSA hardware capabilities (rates, formats, channels) for USB DAC / HDMI."""
    m = re.match(r"^(?:hw|plughw):(\d+),(\d+)$", device_id.strip())
    if not m:
        return {"device_id": device_id, "error": "Invalid ALSA device ID"}

    card, _dev = m.group(1), m.group(2)
    usb_stream = ""
    stream0 = Path(f"/proc/asound/card{card}/stream0")
    if stream0.exists():
        try:
            usb_stream = stream0.read_text(encoding="utf-8").strip()
        except Exception:
            pass

    hw_dump = ""
    try:
        res = subprocess.run(
            ["aplay", "-D", device_id.strip(), "--dump-hw-params", "-d", "1", "/dev/zero"],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        raw = (res.stderr or "") + "\n" + (res.stdout or "")
        lines = [
            ln for ln in raw.splitlines()
            if any(k in ln for k in ("ACCESS:", "FORMAT:", "SUBFORMAT:", "CHANNELS:", "RATE:", "PERIOD_"))
        ]
        hw_dump = "\n".join(lines).strip()
    except Exception as exc:
        hw_dump = f"Unable to probe ALSA hw_params: {exc}"

    structured = parse_playback_capabilities(hw_dump, usb_stream)
    return {
        "device_id": device_id,
        "hw_params": hw_dump or "No hardware parameters reported (device may be busy or unavailable).",
        "usb_stream": usb_stream,
        **structured,
    }


_FORMAT_CACHE: dict[str, tuple[float, str]] = {}


def _extract_stream0_playback_section(stream0_text: str) -> str:
    """Return only the Playback section from `/proc/asound/cardX/stream0`."""
    lines: list[str] = []
    in_playback = False
    for line in stream0_text.splitlines():
        low = line.strip().lower()
        if low.startswith("playback:"):
            in_playback = True
            continue
        if low.startswith("capture:"):
            in_playback = False
            continue
        if in_playback:
            lines.append(line)
    return "\n".join(lines) if lines else stream0_text


_SUPPORTED_FORMATS_CACHE: dict[str, tuple[float, tuple[str, ...]]] = {}

# ALSA token -> CamillaDSP format, best first. Linux usb-audio reports packed 24-bit
# as S24_3LE (CamillaDSP: S24_3_LE); 4-byte right-justified S24_LE is S24_4_RJ_LE.
_ALSA_TO_CAMILLA_FORMATS = (
    ("S32_LE", "S32_LE"),
    ("S24_3_LE", "S24_3_LE"),
    ("S24_3LE", "S24_3_LE"),
    ("S24_LE", "S24_4_RJ_LE"),
    ("S16_LE", "S16_LE"),
)


def parse_camilla_formats(text: str) -> tuple[str, ...]:
    """Map ALSA format tokens in stream0 / hw_params text to CamillaDSP formats, best first."""
    tokens = set(re.findall(r"[A-Z0-9_]+", text or ""))
    found: list[str] = []
    for token, camilla_fmt in _ALSA_TO_CAMILLA_FORMATS:
        if token in tokens and camilla_fmt not in found:
            found.append(camilla_fmt)
    return tuple(found)


def supported_camilla_formats(device_id: str) -> tuple[str, ...]:
    """Return every CamillaDSP playback format the device accepts, best first.

    Returns an empty tuple when the device can't be probed (not an `hw:X,Y` id,
    or not running on an ALSA host), so callers can fall back to defaults.
    """
    now = time.monotonic()
    cached = _SUPPORTED_FORMATS_CACHE.get(device_id)
    if cached and now - cached[0] < 60.0:
        return cached[1]

    found: list[str] = []
    m = re.match(r"^(?:hw|plughw):(\d+),(\d+)$", device_id.strip())
    if m:
        card = m.group(1)
        text = ""
        stream0 = Path(f"/proc/asound/card{card}/stream0")
        if stream0.exists():
            try:
                text = _extract_stream0_playback_section(stream0.read_text(encoding="utf-8"))
            except Exception:
                text = ""
        if not text:
            caps = get_device_capabilities(device_id)
            text = caps.get("hw_params") or ""
        found = list(parse_camilla_formats(text))
    result = tuple(found)
    _SUPPORTED_FORMATS_CACHE[device_id] = (now, result)
    return result


def select_best_pcm_format(device_id: str) -> str:
    """Return the highest supported CamillaDSP ALSA format (S32_LE > S24_3_LE > S24_4_RJ_LE > S16_LE)."""
    now = time.monotonic()
    cached = _FORMAT_CACHE.get(device_id)
    if cached and now - cached[0] < 60.0:
        return cached[1]

    formats = supported_camilla_formats(device_id)
    best = formats[0] if formats else "S32_LE"
    _FORMAT_CACHE[device_id] = (now, best)
    return best


def _extract_stream0_capture_section(stream0_text: str) -> str:
    """Return only the Capture section from `/proc/asound/cardX/stream0`, or empty if absent."""
    lines: list[str] = []
    in_capture = False
    for line in (stream0_text or "").splitlines():
        low = line.strip().lower()
        if low.startswith("capture:"):
            in_capture = True
            continue
        if low.startswith("playback:"):
            in_capture = False
            continue
        if in_capture:
            lines.append(line)
    return "\n".join(lines)


def _stream_channels(capture_text: str, rate: int) -> list[int]:
    """Channel counts a USB capture section offers at ``rate`` (one altset per Channels/Rates pair)."""
    out: list[int] = []
    channels = None
    for line in capture_text.splitlines():
        s = line.strip()
        if s.startswith("Channels:"):
            found = re.search(r"\d+", s)
            channels = int(found.group()) if found else None
        elif s.startswith("Rates:") and channels:
            values = [int(v) for v in re.findall(r"\d+", s)]
            span = "continuous" in s or " - " in s
            if (span and len(values) >= 2 and values[0] <= rate <= values[1]) or (not span and rate in values):
                out.append(channels)
    return out


def capture_channels(device_id: str, rate: int) -> int:
    """How many channels to record from a capture device to get its first two inputs.

    An interface such as a Scarlett 16i16 only opens with all of its channels (18, 14 or 10 by
    rate). Anything that offers two, or that says nothing about itself, is opened with two.
    """
    m = re.match(r"^(?:plug)?hw:(?:CARD=)?([^,]+)", (device_id or "").strip())
    if not m:
        return 2
    ref = m.group(1)
    try:
        cards = [ref] if ref.isdigit() else [
            p.parent.name.replace("card", "")
            for p in Path("/proc/asound").glob("card*/id")
            if p.read_text(encoding="utf-8").strip() == ref
        ]
        text = Path(f"/proc/asound/card{cards[0]}/stream0").read_text(encoding="utf-8", errors="replace")
    except (OSError, IndexError):
        return 2
    offered = _stream_channels(_extract_stream0_capture_section(text), rate)
    return min((c for c in offered if c >= 2), default=2)


def _classify_capture_kind(text: str) -> str:
    """Heuristically classify a capture device as 'dante', 'spdif', or 'analog'."""
    low = (text or "").lower()
    if any(k in low for k in ("avio", "dante", "audinate")):
        return "dante"
    if any(
        k in low
        for k in (
            "spdif",
            "s/pdif",
            "iec958",
            "toslink",
            "optical",
            "coax",
            "wm8804",
            "digi",
            "aes/ebu",
        )
    ):
        return "spdif"
    return "analog"


def _probe_capture_hw_dump(device_id: str) -> str:
    """Probe capture hw_params for non-USB HAT/I2S devices lacking /proc/asound/cardX/stream0."""
    try:
        res = subprocess.run(
            ["arecord", "-D", device_id, "--dump-hw-params", "-d", "1", "/dev/null"],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        raw = (res.stderr or "") + "\n" + (res.stdout or "")
        lines = [
            ln
            for ln in raw.splitlines()
            if any(k in ln for k in ("ACCESS:", "FORMAT:", "CHANNELS:", "RATE:", "Rates:"))
        ]
        return "\n".join(lines).strip()
    except Exception:
        return ""


def _parse_capture_rates_from_text(text: str) -> list[int]:
    rates_set: set[int] = set()
    for line in (text or "").splitlines():
        s = line.strip()
        if s.startswith("Rates:"):
            for tok in re.findall(r"\d+", s):
                val = int(tok)
                if 8000 <= val <= 768000:
                    rates_set.add(val)
        elif s.startswith("RATE:"):
            bracket = re.search(r"\[(\d+)\s+(\d+)\]", s)
            if bracket:
                lo, hi = int(bracket.group(1)), int(bracket.group(2))
                for r in _STANDARD_RATES:
                    if lo <= r <= hi:
                        rates_set.add(r)
            else:
                for tok in re.findall(r"\d+", s):
                    val = int(tok)
                    if 8000 <= val <= 768000:
                        rates_set.add(val)
    return sorted(rates_set)


def probe_capture_hw_params(card_or_device: str) -> ActiveAlsaFormat:
    """Read `/proc/asound/cardX/pcmYc/sub0/hw_params` for an active capture stream."""
    m = re.match(r"^(?:hw|plughw):(?:CARD=([^,]+),DEV=(\d+)|(\d+),(\d+))$", card_or_device.strip())
    if not m:
        return ActiveAlsaFormat()
    if m.group(1) is not None:
        card_ref, dev = m.group(1), m.group(2)
        card = card_ref
        if not card_ref.isdigit():
            for p in Path("/proc/asound").glob("card*/id"):
                try:
                    if p.read_text(encoding="utf-8").strip() == card_ref:
                        card = p.parent.name.replace("card", "")
                        break
                except Exception:
                    continue
    else:
        card, dev = m.group(3), m.group(4)
    hw_params = Path(f"/proc/asound/card{card}/pcm{dev}c/sub0/hw_params")
    if not hw_params.exists():
        return ActiveAlsaFormat()
    try:
        content = hw_params.read_text(encoding="utf-8")
        if "closed" in content:
            return ActiveAlsaFormat()
        fmt = None
        rate = None
        channels = None
        for line in content.splitlines():
            if line.startswith("format:"):
                fmt = line.split(":", 1)[1].strip()
            elif line.startswith("rate:"):
                rate_str = line.split(":", 1)[1].strip().split()[0]
                rate = int(rate_str)
            elif line.startswith("channels:"):
                channels = int(line.split(":", 1)[1].strip())
        return ActiveAlsaFormat(
            format=fmt, rate=rate, channels=channels, bit_depth=_format_to_bits(fmt)
        )
    except Exception:
        return ActiveAlsaFormat()


def select_capture_format_for_depth(supported_formats: list[str], target_bit_depth: int) -> str:
    """Pick the best hardware-supported CamillaDSP/ALSA format matching `target_bit_depth`."""
    if not supported_formats:
        return {16: "S16_LE", 24: "S24_3_LE", 32: "S32_LE"}.get(target_bit_depth, "S32_LE")
    if target_bit_depth == 16:
        for cand in ("S16_LE", "S24_3_LE", "S24_4_RJ_LE", "S32_LE"):
            if cand in supported_formats:
                return cand
    elif target_bit_depth == 24:
        for cand in ("S24_3_LE", "S24_4_RJ_LE", "S32_LE", "S16_LE"):
            if cand in supported_formats:
                return cand
    else:
        for cand in ("S32_LE", "S24_3_LE", "S24_4_RJ_LE", "S16_LE"):
            if cand in supported_formats:
                return cand
    return supported_formats[0]


def _parse_capture_stream_info(capture_text: str) -> dict:
    """Parse supported CamillaDSP formats and sample rates from a stream0/hw_params Capture section."""
    formats = list(parse_camilla_formats(capture_text))
    rates = _parse_capture_rates_from_text(capture_text)
    return {
        "formats": formats,
        "rates": rates,
        "preferred_format": formats[0] if formats else "S32_LE",
        "preferred_rate": 48000 if 48000 in rates else (rates[0] if rates else 48000),
    }


def _get_usb_sysfs_metadata(card: str | int) -> dict[str, str]:
    """Retrieve USB serial, product, and manufacturer strings via sysfs."""
    _, serial = get_usb_device_identity(card)
    meta = {"serial": serial, "vendor_name": "", "model_name": ""}
    sys_card = Path(f"/sys/class/sound/card{card}/device")
    try:
        resolved = sys_card.resolve()
        for parent in [resolved, *resolved.parents]:
            if (parent / "serial").is_file() or (parent / "idVendor").is_file():
                for key, fname in (("model_name", "product"), ("vendor_name", "manufacturer")):
                    fpath = parent / fname
                    if fpath.is_file() and not meta[key]:
                        meta[key] = fpath.read_text(encoding="utf-8", errors="ignore").strip()
                if meta["serial"] or (parent / "idVendor").is_file():
                    break
            if parent.name == "usb" or parent == Path("/sys"):
                break
    except Exception:
        pass
    return meta


def list_capture_devices() -> list[dict]:
    """Enumerate all non-Loopback ALSA capture endpoints (USB, Line-In, S/PDIF HAT, Dante AVIO)."""
    try:
        res = subprocess.run(
            ["arecord", "-l"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if res.returncode != 0:
            return []
    except Exception:
        return []

    devices: list[dict] = []
    for line in res.stdout.splitlines():
        m = _APLAY_LINE_RE.match(line.strip())
        if not m:
            continue
        card = int(m.group(1))
        card_id_raw = m.group(2).strip()
        card_name = m.group(3).strip()
        dev = int(m.group(4))
        dev_name = m.group(6).strip()

        if "loopback" in card_id_raw.lower() or "loopback" in card_name.lower():
            continue

        is_usb = _is_sysfs_usb_card(card)
        alsa_hw_id = f"hw:CARD={card_id_raw},DEV={dev}"

        stream0 = Path(f"/proc/asound/card{card}/stream0")
        capture_text = ""
        if stream0.is_file():
            try:
                capture_text = _extract_stream0_capture_section(
                    stream0.read_text(encoding="utf-8", errors="replace")
                )
            except Exception:
                capture_text = ""
        if not capture_text:
            capture_text = _probe_capture_hw_dump(alsa_hw_id)

        parsed = _parse_capture_stream_info(capture_text)
        usb_meta = _get_usb_sysfs_metadata(card) if is_usb else {"serial": "", "vendor_name": "", "model_name": ""}
        combined = f"{card_id_raw} {card_name} {dev_name} {usb_meta['model_name']} {usb_meta['vendor_name']}"
        input_kind = _classify_capture_kind(combined)
        is_dante = input_kind == "dante"
        bit_depths = sorted(
            {b for b in (_format_to_bits(f) for f in parsed["formats"]) if b is not None}
        )

        devices.append(
            {
                "card_index": card,
                "device_index": dev,
                "card_id": card_id_raw,
                "id": f"hw:{card},{dev}",
                "alsa_device": alsa_hw_id,
                "name": card_name,
                "subdevice_name": dev_name,
                "description": f"{usb_meta['model_name'] or card_name} — {dev_name} ({alsa_hw_id})",
                "is_usb": is_usb,
                "is_dante_avio": is_dante,
                "input_kind": input_kind,
                "usb_serial": usb_meta["serial"],
                "vendor_name": usb_meta["vendor_name"],
                "model_name": usb_meta["model_name"] or card_name,
                "formats": parsed["formats"],
                "bit_depths": bit_depths,
                "sample_rates": parsed["rates"],
                "preferred_format": parsed["preferred_format"],
                "preferred_rate": parsed["preferred_rate"],
            }
        )
    return devices
