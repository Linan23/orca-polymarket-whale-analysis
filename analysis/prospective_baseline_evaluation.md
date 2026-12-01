# Prospective price-only baselines

The evaluator compares persistence and standard-scaled Ridge for the 12-hour and 24-hour probability changes. Both models are scored on the same labeled rows for each horizon. The training fit uses price and price age, a fixed Ridge penalty of 1, and an SVD solver. Linear predictions are clipped to feasible movement given the current price.

## Validate and freeze

Use the recorded-availability historical training partition and a separate independent approval record. The record contains `decision: "approved"`, the reviewer's identity in `reviewer`, the checked historical manifest digest in `training_manifest_sha256`, and the eligible horizon labels in `approved_horizons`.

```bash
python analysis/evaluate_prospective_baselines.py validation \
  --protocol "$FROZEN_PROTOCOL" --train-run "$HISTORICAL_RUN" \
  --training-approval "$TRAINING_APPROVAL" --evaluation-run "$VALIDATION_EXPORT" \
  --evaluation-manifest-sha256 "$VALIDATION_EXPORT_SHA"
```

The live validation export can be evaluated from December 1, 2026 at 01:00 UTC. Each horizon requires at least 20 labeled condition groups in training and validation. Freeze before the holdout release. Use the printed checksum of `baseline_validation.json` to pin the frozen coefficients and settings.

## Score a released holdout

```bash
python analysis/evaluate_prospective_baselines.py holdout --release-holdout \
  --protocol "$FROZEN_PROTOCOL" --evaluation-run "$HOLDOUT_EXPORT" \
  --evaluation-manifest-sha256 "$HOLDOUT_EXPORT_SHA" \
  --frozen-validation "$FROZEN_VALIDATION_RESULT" \
  --frozen-validation-sha256 "$FROZEN_VALIDATION_SHA"
```

The live holdout release is December 5, 2026 at 01:00 UTC. Final scoring consumes the frozen coefficients for matching protocol and enrollment checksums. A single final report is reserved in the cohort directory. The evaluator verifies disjoint condition and token groups and strict feature and label clocks at each stage.

## Read the result

RMSE is primary. MAE, exact-sign directional accuracy and R² are secondary. Constant observed targets have undefined R². The paired 95% interval for linear RMSE minus persistence RMSE uses 2,000 condition-level bootstrap replicates with seed 42. Negative differences favor the linear model. Results cover price-only baselines and need independent claim approval before presentation as findings.
