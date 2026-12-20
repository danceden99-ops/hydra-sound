# Hydra Sound v6.0.1

Documentation fix for v6.0.0. No changes to audio, configuration or the interface.

## Fixed

- The calibration procedure documents are now published in the repository. In v6.0.0 they were still listed as local-only files in `.gitignore`, so these links opened a GitHub "page not found":
  - the **Procedure** help link in **Calibrate → DBA wizard** (`docs/dba_live_nulling_procedure.md`);
  - the **Procedure** help link in **Calibrate → Room EQ wizard** (`docs/dba_and_fir_calibration_procedure.md`);
  - the calibration link in the readme.
- Also published: `docs/dba_technical_background.md`, the background to the DBA design.

## Upgrading

Maintain → Updates → v6.0.1 (classic interface: System → Releases). Nothing in `config.json` or `calibration.json` changes.
