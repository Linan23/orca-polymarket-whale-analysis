# Pooled movement dataset with recorded availability

This feasibility build preserves the condition groups and split intervals from a checksum-verified historical token run. It exports only price and price age as learned features. It omits whale reliability, categories, order books, and final outcomes.

From this checkout, run the builder with a read-only historical PostgreSQL connection in `DATABASE_URL`:

```bash
python analysis/build_recorded_availability_dataset.py --source-run "$FROZEN_TOKEN_RUN"
```

Use the Python environment installed for the project. `FROZEN_TOKEN_RUN` points to the local historical verified-token run with its manifest and original three CSV partitions. The input CSVs supply membership and declared split bounds. The builder reads source trades separately and derives new prices and targets.

- Prediction cutoffs occur at 00:00, 06:00, 12:00, and 18:00 UTC inside the frozen intervals. The test interval ends just after the last frozen test cutoff.
- Recorded availability is the latest of effective trade time, transaction ingestion time, and raw payload collection time. Trades missing a complete availability record are excluded.
- Each price is the latest effective trade strictly available before the cutoff. The price can be up to 24 hours old. Equal effective times use the smallest source transaction ID among records already available.
- Each 12-hour or 24-hour label uses the first retained trade in the corresponding forward one-hour window. The full window must end before the split boundary and at or before the global source watermark. The selected target must also have been recorded before the split boundary. An unavailable first retained target leaves the label blank.
- The global watermark is the latest effective timestamp with raw provenance in the source. It does not establish uninterrupted coverage for each token.

The ignored, owner-only output includes one CSV per split, a manifest of input and output checksums, and label coverage by horizon. The feasibility check requires 20 distinct conditions with labels in every split for each horizon. Independent data and modeling approval is still required, even when the feasibility count passes.
