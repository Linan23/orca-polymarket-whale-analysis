# Prospective movement export

The exporter uses the frozen enrollment and SQLite ledger from the prospective pooled price capture. The ledger remains private and read-only to the exporter.

Check operational capture progress at any time:

```bash
python analysis/export_prospective_movement.py --run-dir "$RUN_DIR" --status
```

The status command reads capture summaries rather than token price rows. For the November cohort, the validation release is December 1, 2026 at 01:00 UTC. Holdout is separately locked until December 5, 2026 at 01:00 UTC, and opening it requires an explicit commitment to the final evaluation.

```bash
python analysis/export_prospective_movement.py --run-dir "$RUN_DIR" \
  --split validation --enrollment-sha256 "$FROZEN_ENROLLMENT_SHA"
```

An authorized final holdout export uses `--split holdout --release-holdout` and the same enrollment checksum. Use the checksum recorded when enrollment was frozen. No date override is available on the command line.

## Row and coverage rules

- Predict at 00:00, 06:00, 12:00, and 18:00 UTC within the requested split. Use the newest effective price recorded strictly before the cutoff, up to 24 hours old.
- Conflicting prices in the latest eligible second leave a cutoff without usable features. A recorded conflict in the earliest target second leaves that horizon blank. The feed does not establish within-second trade order.
- A target uses the earliest price in the inclusive 12–13 or 24–25 hour window. The full effective window needs coverage from the union of complete cohort polls. A poll with failed batches, truncated lookback, or rejected records contributes no interval. This is a bounded feed continuity check. Upstream omissions or unobserved records can still occur.
- Only observations first seen before the split's fixed release time enter its export. The exporter does not use validation outcomes first recorded after release. Validation follow-up finishes before the holdout begins.
- The manifest reports distinct labeled markets and label rows at each horizon, missing and ambiguous prices, polling gaps, and checksums of the export and inputs. An owner-only export may contain token and condition references for auditing. The aggregate manifest contains no row-level prices or identifiers.

Use the current 20-market minimum as a feasibility check. An export does not approve training, select a model, or run final evaluation.
