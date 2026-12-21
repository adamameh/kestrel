"""Kestrel validation harness (Phase 4B). Owned by governance (hard rule 12):
research code may write trials through ``kestrel_validation.harness.run_trial`` and
read results, but cannot edit or delete registry entries or read the holdout."""
