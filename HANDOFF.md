# Hydra Sound — Next Session Handoff

Use this file alongside [SESSION.md](SESSION.md) when starting a fresh chat session.
**Updated 2026-12-20 for `v6.4.0`.** Read [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md), [docs/MULTICHANNEL.md](docs/MULTICHANNEL.md) and the release notes in `docs/` for design background.

---

## Immediate Next Checks / User Testing

1. **Update the boxes to `v6.4.0` (Slave first, then Master) and play music for several minutes, then pull both logs** (Maintain -> Logs & health). Look for the new silence **ERROR** lines (`AES67` TX/RX silence). This answers:
   - **Suspected bug:** the Master's AES67 sender records `hw:Loopback,1,1`, but nothing in the code, installer or ALSA config writes into `hw:Loopback,0,1`, so the rear sub may receive silence. Confirm with the logs (and by listening with the front speakers off). If confirmed, fix the Master loopback tap.
   - Whether the Slave applies the rear DBA filters: open **Maintain -> Logs & health -> Active DSP** (CamillaDSP inspector).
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

- Code lives on the owner's PC (`aiserver`, Windows) at `C:\My Drive\Projects\Antigravity_Projects\Hydra Sound` (working tree) and `C:\GitMetadata\Antigravity_Projects\Hydra Sound.git`; GitHub repo `danceden99-ops/hydra-sound`. Connected read-only via device tools; `git status` cannot run there.
- Sandbox: GraphQL is blocked, so use `gh api` REST for PRs/merges; push with `git -c push.negotiate=true push`. **Tags cannot be created from the sandbox (403): the owner tags.** Give exact commands: checkout main, pull, verify `git log -1 --format=%H`, then `git tag -a vX -m ... <sha>` and `git push origin vX`.
- Never merge/push to `main` without the owner's go-ahead. Never log submitted values, credentials or secrets.
- Validator: CamillaDSP 4.1.3 from `https://github.com/HEnquist/camilladsp/releases/download/v4.1.3/camilladsp-linux-amd64.tar.gz` (curl works), run `camilladsp --check`; `CAMILLADSP_BIN` enables the test.
- CI (`.github/workflows/ci.yml`): Ruff (pinned `0.16.9`), ShellCheck, pytest, headless-Chrome UI smoke on all install profiles. Tags `vX.Y.Z` drive `release.yml` (ARM64 binaries plus Windows sender, 11 assets).
- UI: only `frontend/v2` (vanilla JS, `h()`/`clear()`, Apply bar via `POST /api/v2/apply`, pending changes in `core/pending.js`).
- Hardware: Master Pi 5 `192.168.121.158`, DBA Slave ODROID-C2 `192.168.121.112`.
