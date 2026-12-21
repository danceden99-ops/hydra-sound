# Hydra Sound v6.7.0

Adds native Focusrite Scarlett (2nd / 3rd / 4th Gen) hardware support, including optional module tracking for **`geoffreybennett/scarlett2`** and **`geoffreybennett/fcp-support`** (4th Gen `16i16` / `18i16` / `18i20`).

## Highlights
- **Focusrite Scarlett auto-detection & controls** (`backend/app/audio/focusrite.py`):
  - Detects Focusrite USB interfaces (`idVendor 1235`), generation (`1st`/`2nd`/`3rd`/`4th Gen`), and flags large 4th Gen FCP models (`16i16`, `18i16`, `18i20`).
  - Reads **Clock Source**, **Sync Status**, **MSD ("Easy Start") Mode**, and per-input controls (`48V` Phantom Power, `Air`, `Pad`, `Line/Inst`) via stock `amixer` / Linux `scarlett2` kernel driver (built into Pi OS `6.18.x`).
  - One-click **`Apply Transparent Hydra Routing`** maps physical inputs directly to USB capture and USB playback directly to line outputs, muting conflicting direct monitoring so CamillaDSP owns all DSP/routing.
- **Optional GitHub module updaters** on **`Maintain → Updates`** (alongside `pibuz`, `go-librespot`, `squeezelite`):
  - **`geoffreybennett/scarlett2`** (`scripts/modules/update_scarlett2.sh`) — optional CLI for MSD exit and Focusrite firmware updates.
  - **`geoffreybennett/fcp-support`** (`scripts/modules/update_fcp.sh`) — optional FCP server for 4th Gen `16i16` / `18i16` / `18i20`.
- **Conditional v2 UI card** (`Configure → Output & DSP`, `frontend/v2/views/configure/focusrite.js`):
  - Completely hidden when no Focusrite Scarlett is connected.
  - When connected: displays model, generation, Clock Source selector, Sync Status, MSD warning (if active), FCP install notice (for `16i16`/`18i16`/`18i20`), **`Apply Transparent Hydra Routing`**, and collapsible Advanced input controls.
- **New v2 API endpoints:** `GET /api/v2/focusrite/status`, `POST /api/v2/focusrite/control`, `POST /api/v2/focusrite/apply-passthrough`.
- **Tests:** Added `backend/tests/test_focusrite.py`.

## Upgrading
Install **v6.7.0** from **Maintain → Updates** or with `git pull` on the box. All settings are kept.
