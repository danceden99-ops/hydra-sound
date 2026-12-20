# Hydra Sound v6.3.0

The classic web interface is retired. Everything now runs in the v6 interface at `http://hydrasound.local/`.

## Removed
- **Classic interface** (`frontend/classic`, served at `/classic/`). Old `/classic/...` bookmarks now redirect to `/v2/`, and `/` always opens `/v2/`.
- **Maintain -> System -> Interface** (the switch between the two interfaces) and the `hydra_ui` browser cookie.

## Moved into the v6 interface first
Before removal, the API endpoints the classic page called were compared with those the v6 interface calls. Two features existed only in classic and are now in v6:
- **CamillaDSP inspector:** Maintain -> Logs & health -> **Active DSP** -> *Inspect active filters*. Shows whether DSP or bit-perfect bypass is active, the pipeline (rate, format, device) and every loaded filter (Room EQ, DBA delay/low-pass/PEQ, volume, resampling). Useful on a DBA Slave to confirm the rear filters are loaded.
- **DBA filter package:** Configure -> Network & sync -> DBA actions -> *Download DBA filter package (ZIP)* (master).

Room-mode tones, the walk-the-back-wall checks, IR learning, Wi-Fi, power and the rest were already in v6 (most of them since v6.2.0).

## Kept
- Every `/api/*` endpoint. The v6 interface uses them, and its Apply bar applies settings through the same handlers. `/api/status` and `/api/config` (v1 shape) stay for scripts and Home Assistant.
- The `system.ui_preference` setting stays in `config.json`, unused, so older files load and a rollback to v6.2.x still works.

## Upgrading
Install **v6.3.0** from **Maintain -> Updates**, Slave first, then the Master. All settings are kept. Rollback: install v6.2.0 from the same page.
