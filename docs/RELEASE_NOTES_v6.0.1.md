# Hydra Sound v6.0.1

Documentation fix and one interface notice for v6.0.0. No changes to audio or configuration.

## Fixed

- The calibration procedure documents are now published in the repository. In v6.0.0 they were still listed as local-only files in `.gitignore`, so these links opened a GitHub "page not found":
  - the **Procedure** help link in **Calibrate → DBA wizard** (`docs/dba_live_nulling_procedure.md`);
  - the **Procedure** help link in **Calibrate → Room EQ wizard** (`docs/dba_and_fir_calibration_procedure.md`);
  - the calibration link in the readme.
- Also published: `docs/dba_technical_background.md`, the background to the DBA design.

## Added

- **OS hard volume limit notice in the new interface.** When `HYDRA_HARD_MAX_VOLUME` is set on the box, the new interface now says so, as the classic one does: under the volume slider on the Listen pages (and as the slider's tooltip) and in **Configure → Output & DSP → Volume**, with the effective maximum. The limit itself was already enforced in v6.0.0; only the notice was missing.

## Upgrading

Maintain → Updates → v6.0.1 (classic interface: System → Releases). Nothing in `config.json` or `calibration.json` changes.
