"""Audit exact public fill linkage using ephemeral trader pseudonyms."""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
import csv
from datetime import datetime, timezone
from decimal import Decimal, DecimalException, InvalidOperation
import hashlib
import hmac
import json
from pathlib import Path
import re
import secrets
import sys

import httpx

if __package__:
    from . import backfill_verified_token_targets as trade_feed
    from . import collect_calendar_recovery as recovery
    from . import collect_crypto_coverage_extension as crypto
    from . import collect_targeted_calendar_cohort as targeted
    from . import profile_calendar_evaluation_cohort as calendar
    from . import profile_verified_token_cohort as cohort
else:
    import backfill_verified_token_targets as trade_feed
    import collect_calendar_recovery as recovery
    import collect_crypto_coverage_extension as crypto
    import collect_targeted_calendar_cohort as targeted
    import profile_calendar_evaluation_cohort as calendar
    import profile_verified_token_cohort as cohort


DEFAULT_STAGES = tuple(calendar.OUTPUT_ROOT / name for name in (
    "calendar-43bam0zq", "targeted-h7aa902o", "recovery-s8rxg01o",
    "crypto-extension-d9_10yla", "crypto-extension-ykxyhfdc",
))
STAGE_NAMES = ("baseline", "targeted", "recovery", "first_extension", "final_extension")
ADDRESS = re.compile(r"0x[0-9a-fA-F]{40}")


def verify_cohort_stages(paths: tuple[Path, ...]) -> tuple[tuple, set[str], dict[str, str]]:
    """Validate the calendar evidence chain and return the complete enrollment."""
    b, t, r, first, last = paths
    base, events, conditions, base_hash = targeted.load_baseline(b)
    extra, events, conditions, targeted_hash = recovery.load_supplement(t, base, base_hash, events, conditions)
    recovered, events, conditions, recovery_hash = crypto.checked_recovery(
        r, (base, extra), (base_hash, targeted_hash), events, conditions,
    )
    stages = (base, extra, recovered)
    hashes = (base_hash, targeted_hash, recovery_hash)
    extension, previous_weeks, events, conditions, first_hash = crypto.checked_extension(
        first, stages, hashes, events, conditions,
    )
    directory, final, final_hash = crypto.read_stage(last)
    if (
        tuple(final[field] for field in (
            "baseline_manifest_sha256", "targeted_manifest_sha256", "recovery_manifest_sha256",
            "prior_extension_manifest_sha256",
        )) != (*hashes, first_hash)
        or final.get("category_scope") != "crypto"
    ):
        raise ValueError("Final enrollment does not match its source manifests.")
    as_of = datetime.fromisoformat(final["collection_start_utc"])
    new = [week for week in crypto.extension_weeks(
        as_of, final["october_window_overlaps_noncanonical_exploratory_pilot"], final["july_validation_window"],
    ) if week[0] not in {old[0] for old in previous_weeks}]
    recovery.validate_schedule(calendar.evaluation_weeks(True) + recovery.recovery_weeks() + previous_weeks, new, as_of)
    _, conditions = crypto.checked_membership(directory, final, new, events, conditions)
    stages += (extension, final)
    if crypto.combined_support(stages) != final["coverage_gate"]:
        raise ValueError("The final coverage gate does not reconcile.")
    input_hashes = dict(zip(STAGE_NAMES, (*hashes, first_hash, final_hash)))
    return stages, conditions, input_hashes


def load_cohort_sample(paths: tuple[Path, ...], cap: int = 20) -> tuple[dict, dict, dict]:
    """Select a deterministic trade-bearing sample from the verified stages."""
    stages, conditions, input_hashes = verify_cohort_stages(paths)
    trade_keys = defaultdict(set)
    membership = {}
    for path, stage in zip(paths, stages):
        for week in stage["partitions"]:
            with (path / f"{week}_tokens.csv").open(newline="", encoding="utf-8") as handle:
                for row in csv.DictReader(handle):
                    token = row["token_id"]
                    value = (row["condition_id"], row["outcome"])
                    if token in membership and membership[token] != value:
                        raise ValueError("A token maps to conflicting enrolled outcomes.")
                    membership[token] = value
            with (path / f"{week}_trades.csv").open(newline="", encoding="utf-8") as handle:
                for row in csv.DictReader(handle):
                    condition, token = row["condition_id"], row["token_id"]
                    if condition not in conditions or membership.get(token, (None,))[0] != condition:
                        raise ValueError("A trade falls outside the verified enrollment.")
                    trade_keys[condition].add((
                        token, int(row["trade_epoch_seconds"]), Decimal(row["price"]), row["transaction_hash"].lower(),
                    ))
    selection = sorted(
        trade_keys,
        key=lambda condition: hashlib.sha256(("reliability-linkage-v1/" + condition).encode()).hexdigest(),
    )[:cap]
    sample = {condition: trade_keys[condition] for condition in selection}
    selected_tokens = {key[0] for keys in sample.values() for key in keys}
    selected_metadata = {token: membership[token] for token in selected_tokens}
    return sample, selected_metadata, input_hashes


def pseudonymize(value: object, secret: bytes) -> str | None:
    if not isinstance(value, str) or not ADDRESS.fullmatch(value) or int(value, 16) == 0:
        return None
    return hmac.new(secret, value.lower().encode(), hashlib.sha256).hexdigest()


def match_fills(raw_rows: list[dict], keys: set[tuple], official: dict[str, dict], secret: bytes) -> tuple[dict, Counter]:
    """Link frozen observation keys, marking conflicting fills ambiguous."""
    candidates = defaultdict(set)
    rejected = set()
    counts = Counter()
    for raw in raw_rows:
        try:
            price = Decimal(str(raw.get("price")))
            if not price.is_finite():
                continue
            key = (
                raw.get("token_id"), raw.get("timestamp"), price,
                str(raw.get("transaction_hash") or "").lower(),
            )
            if key not in keys:
                continue
        except (InvalidOperation, TypeError):
            continue
        try:
            if trade_feed.normalize_trade(raw, official) != key:
                raise ValueError("Unverified trade metadata.")
            trader = pseudonymize(raw.get("proxy_wallet"), secret)
            side = str(raw.get("side") or "").lower()
            size = Decimal(str(raw.get("size")))
            if trader is None or side not in {"buy", "sell"} or not size.is_finite() or size <= 0:
                raise ValueError("Incomplete fill metadata.")
            notional = size * key[2]
            fingerprint = (trader, side, size, notional)
        except (DecimalException, ValueError):
            rejected.add(key)
            continue
        if fingerprint in candidates[key]:
            counts["repeated_source_records"] += 1
        candidates[key].add(fingerprint)

    linked = {}
    for key in keys:
        matches = candidates.get(key, set())
        if len(matches) > 1 or (matches and key in rejected):
            counts["ambiguous_keys"] += 1
        elif key in rejected:
            counts["rejected_metadata_keys"] += 1
        elif matches:
            linked[key] = next(iter(matches))
            counts["linked_keys"] += 1
        else:
            counts["missing_keys"] += 1
    return linked, counts


def audit(paths: tuple[Path, ...], cap: int, max_pages: int) -> dict:
    sample, metadata, hashes = load_cohort_sample(paths, cap)
    counts, trader_matches = Counter(), Counter()
    secret = secrets.token_bytes(32)
    with recovery.RecoveryClient(timeout=20) as client:
        rows_by_token = cohort.official_token_rows(client, list(metadata))
        verified = {}
        for token, (condition, outcome) in metadata.items():
            rows = rows_by_token.get(token, [])
            status, canonical = cohort.verify_token(
                {"token_id": token, "condition_ref": condition, "outcome": outcome}, rows,
            )
            if status == "verified" and canonical == condition:
                verified[token] = rows[0]
        if len(verified) != len(metadata):
            raise ValueError("Current official token data differs from the enrolled sample.")

        def collect(condition):
            keys = sample[condition]
            raw_rows, complete, oldest = trade_feed.fetch_condition_batch(
                client, [condition], min(key[1] for key in keys), max_pages,
            )
            covered = keys if complete else {key for key in keys if oldest is not None and key[1] > oldest}
            linked, totals = match_fills(raw_rows, covered, verified, secret)
            totals["unresolved_page_limited_keys"] += len(keys) - len(covered)
            totals["conditions_with_linked_keys"] += bool(linked)
            totals["complete_conditions" if complete else "page_limited_conditions"] += 1
            return totals, Counter(record[0] for record in linked.values())

        with ThreadPoolExecutor(max_workers=3) as workers:
            for totals, traders in workers.map(collect, sample):
                counts.update(totals)
                trader_matches.update(traders)
    return {
        "retrieved_at_utc": datetime.now(timezone.utc).isoformat(),
        "source_manifest_sha256": hashes,
        "sampled_conditions": len(sample),
        "frozen_trade_observation_keys": sum(map(len, sample.values())),
        "matching_counts": dict(counts),
        "linked_distinct_trader_pseudonyms": len(trader_matches),
        "linked_traders_with_at_least_10_matches_in_sample": sum(n >= 10 for n in trader_matches.values()),
        "point_in_time_availability_proven_by_refetch": False,
        "linked_keys_eligible_as_prior_history_from_this_refetch": 0,
        "trader_pseudonyms_persisted": False,
        "scope": "bounded taker-side condition-trade linkage pilot; no complete trader histories or score",
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stages", type=Path, nargs=5, default=DEFAULT_STAGES)
    parser.add_argument("--conditions", type=int, choices=range(1, 21), default=20)
    parser.add_argument("--max-pages", type=int, choices=range(1, 31), default=16)
    args = parser.parse_args()
    try:
        report = audit(tuple(args.stages), args.conditions, args.max_pages)
    except httpx.HTTPStatusError as exc:
        print(f"Trader linkage audit stopped with HTTP status {exc.response.status_code}.", file=sys.stderr)
        return 2
    except (httpx.RequestError, ValueError, OSError, KeyError, InvalidOperation) as exc:
        print(f"Trader linkage audit stopped ({type(exc).__name__}).", file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
