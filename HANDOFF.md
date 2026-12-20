# Hydra Sound — Next Session Handoff

Use this file alongside [SESSION.md](SESSION.md) when starting a fresh chat session.
**Updated 2026-12-20 for `v6.4.0` plus the unreleased branch `feat/dba-wizard-existing-sweeps-feet`.** Read [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md), [docs/MULTICHANNEL.md](docs/MULTICHANNEL.md) and the release notes in `docs/` for design background.

---

## Immediate Next Checks / User Testing

1. **Fix the Master loopback tap (confirmed bug, top priority).** The v6.4.0 logs (2026-12-20) show the rear sub gets digital silence: the Master's AES67 sender records `hw:Loopback,1,1` but with `alsa_cdsp` CamillaDSP plays only to the DAC, so nothing writes `hw:Loopback,0,1`. Make the Master's CamillaDSP output go to the DAC *and* the loopback (an ALSA `multi`/tee PCM like `multichannel.py` builds, loopback clocked from the DAC card via `snd-aloop timer_source`), then confirm with the new silence ERROR lines going away and by listening with the fronts off. Needs hardware testing; the DBA wizard cannot be verified end to end until this works.
   - Also: the Slave clock was 37 s behind (Master `phc2sys -O 0`); the branch changes it to `-O 37`, to be verified with `date -u` on both boxes. And check whether the Slave applies the rear DBA filters (**Maintain -> Logs & health -> Active DSP** on the Slave; its log shows bit-perfect bypass). The new log header block (DBA / PTP diagnostics) gathers the facts for both.
   - Volume safety: a hardware mixer that fails while playing now falls back to Software DSP with a log WARNING and a GUI banner (`VolumeController._fall_back_to_software`). Not exercised on real hardware.
1b. **Review and merge the unreleased branch `feat/dba-wizard-existing-sweeps-feet`** (skip-measure and stored-sweeps path in the DBA wizard, feet/meters setting, PTP log fix and Master `phc2sys -O 37`, diagnostics block in the log, volume-safety fixes; draft `docs/RELEASE_NOTES_v6.5.0.md`). Owner decides the version (suggest `v6.4.1` or `v6.5.0`) and tags; add release notes then.
2. **Verify the release itself.** v6.4.0 was tagged by the owner (tag object `9b2fca5`, commit `2ddc468f564c346d10cb124114147265682de46d`). At the time of writing `HydraAES67Sender.exe` was attached and the ARM64 build was still running. Expect 11 assets. Check that `main` and the tag match on GitHub and on the PC. Also confirm that v6.3.0's assets attached (never checked).
3. **Multichannel is untested on hardware** (RME Digiface USB first target, one input at a time). First test with multichannel disabled (default 1-in/1-out must be unchanged), then enable and test local buses, then AES67 buses. `snd-aloop timer_source=<card>` goes to `/etc/modprobe.d/hydra-aloop.conf` and is active only after a reboot.
4. **Crossover with real drivers:** test with the tweeter disconnected or amplifier off first. Expected behavior: every bus joining a crossover is muted; a tweeter without an HPF >= 500 Hz stays silent and the UI/log say so (`Crossover protection: ... is MUTED`).

---

## Known Issues / Code Backlog

1. **Stereo path `S24_4_RJ_LE`:** `bit_depth_to_alsa_format` can return a format CamillaDSP 4.1.3 rejects (valid: S16_LE, S24_3_LE, S24_4_LE, S32_LE). The user's SMSL uses 32-bit, so unaffected. Multichannel already uses valid names.
2. **Qobuz 10 s wait on sample-rate change** between tracks (`drain deadline hit`).
3. **Slave idle CPU ~117%** (uvicorn); not investigated.
4. **AES67 TX truncates S32 to L24 without dither** in the generic path (`encode_pcm_to_aes67`); the DBA path was fixed in v6.1.
5. **Rate matching (PR #22) not hardware-verified;** `rate_match` config is the kill switch.
6. **No "not bit-perfect" warning** for quantized hardware mixers below 100%.
7. Multichannel limits: one FIR bus max; AES67 buses need a fixed rate; live EQ swap is refused while multichannel is on (always requires DSP); `system.ui_preference` remains in config but is unused.
8. Pre-existing room test of 60-65 Hz mode with the single rear sub (raise Low-Pass 50 -> 75-80 Hz and measure with REW) is still open.

---

## Environment / Workflow Notes

- Code lives on the owner's PC (`aiserver`, Windows) at `C:\My Drive\Projects\Antigravity_Projects\Hydra Sound` (working tree; the project instructions' path without `Projects\` does not exist) and `C:\GitMetadata\Antigravity_Projects\Hydra Sound.git`; GitHub repo `danceden99-ops/hydra-sound`. Reach it with Desktop Commander (`list_directory`, `read_file`, `start_process` with PowerShell, `git` works there). The PC's Python has no pytest/fastapi: run tests in the sandbox (`add_repo` read clone, `python -m venv`, `pip install -r backend/requirements.txt pytest httpx ruff==0.16.9`, `PYTHONPATH=backend pytest backend/tests`). Headless UI test: `npm i` in `tools/ui_e2e`, stub `aplay`/`speaker-test`/`arecord` on `PATH`, start uvicorn on a scratch config (see the header of `e2e.mjs`), `CHROME=/usr/bin/google-chrome node tools/ui_e2e/e2e.mjs`.
- Sandbox: GraphQL is blocked, so use `gh api` REST for PRs/merges; push with `git -c push.negotiate=true push`. **Tags cannot be created from the sandbox (403): the owner tags.** Give exact commands: checkout main, pull, verify `git log -1 --format=%H`, then `git tag -a vX -m ... <sha>` and `git push origin vX`.
- Never merge/push to `main` without the owner's go-ahead. Never log submitted values, credentials or secrets.
- Validator: CamillaDSP 4.1.3 from `https://github.com/HEnquist/camilladsp/releases/download/v4.1.3/camilladsp-linux-amd64.tar.gz` (curl works), run `camilladsp --check`; `CAMILLADSP_BIN` enables the test.
- CI (`.github/workflows/ci.yml`): Ruff (pinned `0.16.9`), ShellCheck, pytest, headless-Chrome UI smoke on all install profiles. Tags `vX.Y.Z` drive `release.yml` (ARM64 binaries plus Windows sender, 11 assets).
- UI: only `frontend/v2` (vanilla JS, `h()`/`clear()`, Apply bar via `POST /api/v2/apply`, pending changes in `core/pending.js`).
- Hardware: Master Pi 5 `192.168.121.158`, DBA Slave ODROID-C2 `192.168.121.112`.
