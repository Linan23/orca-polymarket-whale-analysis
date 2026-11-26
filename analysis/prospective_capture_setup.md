# Run the prospective collector from a checkout

Use the project's Python environment with `requirements.txt` installed. The package manifest pins the recorder, its repository dependencies, and the category configuration. The launcher installs the original recorder bytes into an ignored, owner-only run directory. Its digest can be checked against the recorder fingerprint in the frozen enrollment.

## Resume a frozen cohort

1. Stop polling in the original checkout before starting a replacement worker.
2. Create an owner-only direct child of `data_platform/runtime/verified-token-datasets` inside this checkout.
3. Copy the original private `protocol.json` and `enrollment.json` there. Copy the stopped run's SQLite ledger or use SQLite's consistent backup operation. Preserve the original first-seen timestamps and file modes.
4. Use the protocol and enrollment SHA-256 digests recorded when the run was frozen.

Run one capture:

```bash
python analysis/run_prospective_capture.py --run-dir "$RUN_DIR" \
  --protocol-sha256 "$PROTOCOL_SHA" --enrollment-sha256 "$ENROLLMENT_SHA"
```

Add `--poll` to repeat in the foreground every five minutes. The worker writes a completion marker after its last attempt at or after the declared follow-up time. Poll coverage depends on the machine remaining awake and online. The aggregate result reports failures and incomplete pages.

The launcher verifies each pinned input and preserves any already installed matching recorder. Restoring the private ledger before resuming preserves earlier observations. The protocol and enrollment hash checks apply on every capture.

## Enroll a new cohort

Start with a separate future-dated, owner-only prospective protocol. Supply `--enroll` and its pinned protocol digest before the validation window starts. New enrollment verifies the earlier calendar manifests and historical token exclusion list. Those private inputs stay in their original ignored runtime locations and must be available locally for that step. Use the enrollment checksum printed on first capture for subsequent runs.

The prospective exporter consumes the same frozen run directory. Its status command reads operational capture summaries. Its dated split releases and training gates remain in effect. Keep ledgers, cohort membership, and generated rows outside Git.
