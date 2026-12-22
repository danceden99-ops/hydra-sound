# Hydra Sound — Next Session Handoff

Use this file alongside [SESSION.md](SESSION.md) when starting a fresh chat session.  
**Updated:** 2026-12-22 for **`v6.8.7`** (`e0a9d29`, `main` at `13c0586`).

---

## Immediate Next Checks / User Testing

1. **Update all 3 nodes to `v6.8.7`** from **Cluster Manager** (`Update app`) or **Maintain → Updates**:
   - Master / Leader: Pi 5 (`192.168.121.158`)
   - Rear DBA Slave / Follower: ODROID-C2 (`192.168.121.112`)
   - EQ Closet Follower: Pi 4 (`192.168.121.188`, **Focusrite Scarlett 6i6 2nd Gen**)
2. **Test new `v6.8.5`–`v6.8.7` features on hardware:**
   - **Focusrite graphical console (`eq-closet`):** test Output device rescan (`hw:4,0`), Overview & Presets, interactive SVG Routing Patchbay, Mixer Matrix, I/O Strips, and Level Meters.
   - **Cluster Manager:** test clickable follower `ip:port` links, single consolidated `Network name`, and profile switching propagation (`Music (FIR)` ↔ `Home Theater (IIR)`).
   - **Read-only AVR Calibration Helper (`Calibrate → Calibration Plan`):** enter `192.168.121.199` (Yamaha, `Pattern 2`), click **1. Read & save baseline (before Hydra)**, verify active pattern (`Pattern 2`) and `90 ms` (`Auto`) lip-sync readout, and preview `35 ms` `low` mode table.
   - **Offline Calibration Docs:** click help links inside **DBA Wizard** and **Room EQ Wizard** to confirm `/help/<doc>.md` opens locally with anchor jump.
   - **IR Remote:** verify **`Mute (toggle)`**, discrete **`External Input ON/OFF`**, and discrete **`Profile: Music / Home Theater / Custom`**.
3. **Yamaha RX-A3060 Home Theater trial:**
   - Use **`low`** latency mode (`~26–42 ms`, IIR/crossover — no FIR on L/R during video).
   - Keep RX-A3060 `Pattern_2` baseline saved; remember **`80.0 ft` = earliest (least delay)** and **`1.0 ft` = latest (most delay)**.
   - Switch Lip Sync from **`Auto`** → **`Manual`** (`max(0, 90 − ΔT_hydra)` ≈ **`~55 ms`** for `35 ms` `low` mode).
4. **Pending `v6.4.0` `max_volume` safety-audit items (do NOT fix without user permission):**
   - Documented 6 edge-case items earlier in the conversation; ask user before applying any fixes.

---

## Known Minor Notes / Backlog

- `geoffreybennett/fcp-support/releases/latest` returns harmless `404` (no releases published yet; `httpx` silenced in `v6.8.3`).
- `squeezelite` runs with `-d all debug` (~`164.5 MB` RSS on Pi 5 Master); optional cleanup later if RAM reduction is needed.
- On future **Scarlett 16i16 (4th Gen)** arrival: install `fcp-server` via **Maintain → Updates** and test Monitor Groups / Autogain / Safe strips.
- Denon/Marantz `Speaker Preset 1 / 2` auto-detection can be added once tested against a live 2020+ unit.

---

## Environment / Workflow Notes

- **Workspace:** `c:\My Drive\Projects\Antigravity_Projects\Hydra Sound` (git metadata in `c:\GitMetadata`).
- **GitHub repo:** `danceden99-ops/hydra-sound` (`gh` authenticated with `repo` and `workflow` scopes).
- **Windows PowerShell 5.1:** avoid `&&`/`||` chaining (use `;`), run `git push`/`pull`/`fetch` and `gh` with `BypassSandbox: true`.
- **Local Python:** stdlib `py_compile` and direct unit test imports work; `pytest`/`psutil`/`httpx` are not installed locally (full pytest runs in GitHub Actions CI).
- **JS syntax checks:** `node --check <file.js>`.
- **Local `.docx` builder:** zero-dependency script was in scratch dir; local `docs/Hydra Sound Latency System Requirements and Specs.docx` is rebuilt from `.md` + `docs/screenshots/`.
