# Recommended USB Port Layout for Hydra Sound (Raspberry Pi 5)

A **Raspberry Pi 5** has **two independent USB controllers** (`xhci-hcd.0` and `xhci-hcd.1`), each driving one pair of rear USB ports. Keeping high-bandwidth USB audio devices on **separate controllers** prevents packet drops, stalls, and clock contention — especially at 96 kHz / 14 channels on a Focusrite Scarlett 16i16 (4th Gen).

---

## 1. Recommended Port Assignment

| Controller | Linux Bus | Recommended Devices | Why |
| :--- | :--- | :--- | :--- |
| **`xhci-hcd.0`** | Bus `001` (480M) / `002` (5000M) | **Focusrite Scarlett 16i16 (4th Gen)** (`480M`) + low-speed HID (`flirc` `12M`) | Gives the 16i16's 14-channel 96 kHz isochronous stream its own controller. |
| **`xhci-hcd.1`** | Bus `003` (480M) / `004` (5000M) | **Primary Stereo USB DAC** (e.g., SMSL USB AUDIO, `480M`) — or second USB audio interface | Completely isolates the stereo DAC from the 16i16. |

> **What NOT to do:**
> - **Do not plug two USB audio interfaces into the same USB port bank** (same `xhci-hcd.X` controller).
> - **Known Pi 5 issue:** Running a **Scarlett Solo** and a **Scarlett 16i16 at 96 kHz** simultaneously on the same Pi 5 drops every second USB packet on the 16i16. Use separate controllers — or run at 48 kHz if both must be active.
> - **Avoid unpowered USB hubs** for DACs or audio interfaces. Connect directly to the Pi 5 ports with the official **27 W (5.1 V / 5 A)** power supply.

---

## 2. Full-Duplex Start Order on Scarlett 16i16 (`Implicit Feedback Mode`)

The Focusrite Scarlett 16i16 (4th Gen) runs Linux `snd-usb-audio` with **`Implicit Feedback Mode: Yes`** — its playback endpoint (`0x01 OUT`) derives clocking from its capture endpoint (`0x81 IN`).

**Hardware-verified on Pi 5 + CamillaDSP 4.1.3 (96 kHz, 14 ch, 2027-01-01):**

| Test Order | Result | Stalls |
| :--- | :--- | :---: |
| **`arecord` first → `CamillaDSP` second** | `3.0 s` finishes in `1.01–1.13 s` (drops after ~43 ms) | **6–7** |
| **`CamillaDSP` first → `arecord` second** | Clean full `3.26 s` playback & capture | **0** |
| **`CamillaDSP` alone (normal playback)** | Clean `3.00–3.06 s` at chunk sizes `256–2048` | **0** |

**What this means for Hydra Sound:**
- **Normal streaming** (Qobuz, Spotify, AirPlay, etc.) is unaffected (`stalls=0`).
- **Loop tests & measurement tools** that open both `arecord` and `CamillaDSP` on the same 16i16 must start **playback (`CamillaDSP` / `aplay`) first**, then capture (`arecord`) ~0.3 s later.
- **Line / ADAT input (movies):** When switching the Master to run full-duplex on the 16i16, check CamillaDSP's log for `PB: device stalled` on first test.

---

## 3. Verified Working Layout (Master Pi 5, `hydrasound`)

```text
  Bus 001 [xhci-hcd.0, 480M]
    ├── 1-1  Scarlett 16i16 4th Gen  (hw:1,0, 480M, FCP ready)
    └── 1-2  flirc USB IR receiver   (12M HID)

  Bus 003 [xhci-hcd.1, 480M]
    └── 3-2  SMSL USB AUDIO          (hw:2,0, 480M)
```

---

## 4. Quick Verification Script

Run this over SSH on any Hydra Sound box to confirm controller separation, ALSA card mapping, and kernel health:

```bash
echo "=== USB Controller Tree ==="
lsusb -t

echo ""
echo "=== USB Audio Devices & Controllers ==="
for d in /sys/bus/usb/devices/*; do
  [ -f "$d/product" ] || continue
  prod=$(cat "$d/product" 2>/dev/null)
  case "$prod" in
    *Scarlett*|*SMSL*|*flirc*|*Flirc*)
      path=$(readlink -f "$d" | grep -oE 'xhci-hcd\.[0-9]+')
      spd=$(cat "$d/speed" 2>/dev/null)
      echo "  $(basename "$d")  [${path:-?}]  ${spd}M  $prod"
      ;;
  esac
done

echo ""
echo "=== ALSA Cards ==="
cat /proc/asound/cards

echo ""
echo "=== Hydra Configured Output ==="
grep -oE '"device_id": *"[^"]+"|"device_name": *"[^"]+"' /etc/hydrasound/config.json | head -n 4

echo ""
echo "=== Recent USB/Audio Kernel Warnings ==="
sudo dmesg | grep -iE "usb|xhci|snd|disconnect|reset|error" | tail -n 15
```
