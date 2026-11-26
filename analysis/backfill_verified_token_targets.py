"""Collect public exact-token trades to extend frozen validation and holdout targets."""

from __future__ import annotations

import argparse
from bisect import bisect_left
from collections import Counter, defaultdict
import csv
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import json
from pathlib import Path
import re
import sys
import tempfile

import httpx

if __package__:
    from . import profile_verified_token_cohort as cohort
else:
    import profile_verified_token_cohort as cohort


ROOT = Path(__file__).resolve().parents[1] / "data_platform" / "runtime"
ENDPOINT = "https://data-api.polymarket.com/v2/trades"
HORIZONS = (12, 24)
TX_HASH = re.compile(r"0x[0-9a-fA-F]{64}")


def fetch_condition_batch(
    client: httpx.Client, conditions: list[str], earliest: int, max_pages: int,
) -> tuple[list[dict], bool, int | None]:
    """Read descending cursor pages and report whether the lower bound was crossed."""
    if not 1 <= len(conditions) <= 20 or max_pages < 1:
        raise ValueError("Invalid condition batch or page limit.")
    if any(cohort.normalized_condition(condition) != condition for condition in conditions):
        raise ValueError("Invalid condition identifier.")
    params = {"condition": ",".join(conditions), "limit": "1000", "taker_only": "true"}
    seen_cursors = set()
    retained = []
    oldest = None
    for _ in range(max_pages):
        response = client.get(ENDPOINT, params=params)
        response.raise_for_status()
        envelope = response.json()
        if not isinstance(envelope, dict):
            raise ValueError("Invalid trade response.")
        rows, pagination = envelope.get("data"), envelope.get("pagination")
        if not isinstance(rows, list) or not isinstance(pagination, dict):
            raise ValueError("Invalid trade page.")
        if "next_cursor" not in pagination:
            raise ValueError("Trade page does not declare its continuation cursor.")
        cursor = pagination["next_cursor"]
        if "has_more" in pagination and pagination["has_more"] is not (cursor is not None):
            raise ValueError("Trade page continuation metadata is contradictory.")
        for row in rows:
            timestamp = row.get("timestamp") if isinstance(row, dict) else None
            if type(timestamp) is not int or timestamp < 0 or (oldest is not None and timestamp > oldest):
                raise ValueError("Trade feed has an invalid descending timeline.")
            oldest = timestamp
            if timestamp >= earliest:
                retained.append(row)
        if cursor is None or (oldest is not None and oldest < earliest):
            return retained, True, oldest
        if not isinstance(cursor, str) or not cursor or cursor in seen_cursors or not rows:
            raise ValueError("Trade feed did not advance its pagination.")
        seen_cursors.add(cursor)
        params = {**params, "cursor": cursor}
    return retained, False, oldest


def normalize_trade(raw: dict, expected: dict[str, dict]) -> tuple[str, int, Decimal, str] | None:
    """Keep only verified token trade identity, UTC epoch time, price and tie key."""
    token = raw.get("token_id")
    if not cohort.valid_token_id(token) or token not in expected:
        return None
    official = expected[token]
    condition = cohort.normalized_condition(raw.get("condition_id"))
    valid_conditions = {
        cohort.normalized_condition(official.get(field))
        for field in ("condition_id", "structural_condition_id")
    }
    raw_index = raw.get("outcome_index")
    timestamp, source_id = raw.get("timestamp"), raw.get("transaction_hash")
    if (
        not condition or condition not in valid_conditions
        or type(raw_index) is not int or raw_index != official["outcome_index"]
        or cohort.normalized_outcome(raw.get("outcome")) != cohort.normalized_outcome(official["outcome"])
        or type(timestamp) is not int or timestamp < 0
        or not isinstance(source_id, str) or not TX_HASH.fullmatch(source_id)
    ):
        raise ValueError("Returned trade does not match its verified token metadata.")
    try:
        price = Decimal(str(raw.get("price")))
    except InvalidOperation as exc:
        raise ValueError("Returned trade has an invalid price.") from exc
    if not price.is_finite() or not 0 <= price <= 1:
        raise ValueError("Returned trade price falls outside [0, 1].")
    return token, timestamp, price, source_id.lower()


def backfill_row(
    row: dict, trades: list[tuple[str, int, Decimal, str]],
    upper: datetime | None, complete: bool, oldest_timestamp: int | None,
) -> dict:
    """Fill blank labels from the earliest trade in an untruncated eligible window."""
    updated = dict(row)
    cutoff = datetime.fromisoformat(row["feature_cutoff_at"])
    for horizon in HORIZONS:
        observed = f"target_observed_at_{horizon}h"
        label = f"probability_change_{horizon}h"
        if row[observed] or row[label]:
            continue
        start = cutoff + timedelta(hours=horizon)
        if (upper is not None and start >= upper) or (
            not complete and (oldest_timestamp is None or start.timestamp() <= oldest_timestamp)
        ):
            continue
        index = bisect_left(trades, start.timestamp(), key=lambda trade: trade[1])
        if index == len(trades):
            continue
        token, timestamp, price, key = trades[index]
        if token != row["token_id"]:
            raise ValueError("Token trade rows were grouped incorrectly.")
        time = datetime.fromtimestamp(timestamp, timezone.utc)
        if time > start + timedelta(hours=1) or (upper is not None and time >= upper):
            continue
        # The API does not expose a unique log index for every fill. If the
        # first time and hash identify conflicting prices, leave the label blank.
        for sibling in trades[index + 1:]:
            if (sibling[1], sibling[3]) != (timestamp, key):
                break
            if sibling[2] != price:
                break
        else:
            sibling = None
        if sibling is not None and (sibling[1], sibling[3]) == (timestamp, key):
            continue
        updated[observed] = time.isoformat()
        updated[label] = str(price - Decimal(row["price_at_cutoff"]))
    return updated


def coverage(rows: list[dict]) -> dict:
    return {
        f"{h}h": {
            "rows": sum(bool(r[f"target_observed_at_{h}h"]) for r in rows),
            "conditions": len({r["condition_ref"] for r in rows if r[f"target_observed_at_{h}h"]}),
        }
        for h in HORIZONS
    }


def load_partition(directory: Path, manifest: dict, name: str) -> list[dict]:
    path = directory / f"{name}.csv"
    if hashlib.sha256(path.read_bytes()).hexdigest() != manifest["partitions"][name]["sha256"]:
        raise ValueError("Frozen partition checksum did not match.")
    with path.open(newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


def extend_partition(client, rows, upper, sample_size, max_pages, verification):
    # Fixed ordering of condition IDs before viewing coverage or API results.
    conditions = sorted(
        {row["condition_ref"] for row in rows},
        key=lambda value: hashlib.sha256(("late-target-pilot-v1/" + value).encode()).hexdigest(),
    )[:sample_size]
    audit = Counter()
    indexes = defaultdict(list)
    for index, row in enumerate(rows):
        indexes[row["condition_ref"]].append(index)
    updated = list(rows)
    for offset in range(0, len(conditions), 20):
        batch = conditions[offset : offset + 20]
        batch_indexes = [index for condition in batch for index in indexes[condition]]
        earliest = min(
            int(datetime.fromisoformat(rows[index]["feature_cutoff_at"]).timestamp()) + 12 * 3600
            for index in batch_indexes
        )
        found, complete, oldest = fetch_condition_batch(client, batch, earliest, max_pages)
        audit["complete_batches" if complete else "page_limited_batches"] += 1
        tokens = {rows[index]["token_id"] for index in batch_indexes}
        expected = {token: verification[token] for token in tokens if token in verification}
        usable = defaultdict(list)
        for raw in found:
            trade = normalize_trade(raw, expected)
            if trade is not None:
                usable[trade[0]].append(trade)
        for group in usable.values():
            group.sort(key=lambda trade: (trade[1], trade[3], trade[2]))
        audit["valid_target_source_trades"] += sum(map(len, usable.values()))
        for index in batch_indexes:
            row = rows[index]
            updated[index] = backfill_row(row, usable[row["token_id"]], upper, complete, oldest)
    return updated, {"sampled_conditions": len(conditions), **audit}


def run(source: Path, sample_size: int, max_pages: int) -> dict:
    source = source.resolve()
    if not source.is_relative_to(ROOT) or not 1 <= sample_size <= 10000 or not 1 <= max_pages <= 100:
        raise ValueError("Use a local runtime dataset and bounded collection limits.")
    manifest_path = source / "manifest.json"
    manifest_bytes = manifest_path.read_bytes()
    manifest = json.loads(manifest_bytes)
    names = ("validation", "test")
    partitions = {name: load_partition(source, manifest, name) for name in names}
    token_rows = {row["token_id"]: row["condition_ref"] for rows in partitions.values() for row in rows}
    result = {}
    with httpx.Client(timeout=20) as client:
        official = cohort.official_token_rows(client, list(token_rows))
        verified = {}
        for token, condition in token_rows.items():
            records = official.get(token, [])
            if len(records) != 1:
                raise ValueError("Frozen token metadata lookup changed.")
            status, _ = cohort.verify_token(
                {"token_id": token, "condition_ref": condition, "outcome": records[0].get("outcome")},
                records,
            )
            if status != "verified":
                raise ValueError("Frozen token condition mapping changed.")
            verified[token] = records[0]
        for name, rows in partitions.items():
            upper = datetime.fromisoformat(manifest["boundaries"]["test_start"]) if name == "validation" else None
            result[name] = extend_partition(client, rows, upper, sample_size, max_pages, verified)

    directory = Path(tempfile.mkdtemp(prefix="target-backfill-", dir=source.parent))
    report = {
        "scope": "bounded missing-target-only extension of the existing chronological partitions",
        "source_manifest_sha256": hashlib.sha256(manifest_bytes).hexdigest(),
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "source_endpoint": ENDPOINT,
        "collector_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "max_pages_per_batch": max_pages,
        "training_approved": False,
        "partitions": {},
    }
    for name, (rows, audit) in result.items():
        path = directory / f"{name}.csv"
        with path.open("x", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=list(partitions[name][0]))
            writer.writeheader()
            writer.writerows(rows)
        path.chmod(0o600)
        report["partitions"][name] = {
            **audit, "before": coverage(partitions[name]), "after": coverage(rows),
            "file": path.name, "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        }
    manifest_output = directory / "manifest.json"
    manifest_output.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    manifest_output.chmod(0o600)
    return {**report, "output_directory": str(directory)}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("--conditions-per-split", type=int, default=120)
    parser.add_argument("--max-pages-per-batch", type=int, default=10)
    args = parser.parse_args()
    try:
        report = run(args.source, args.conditions_per_split, args.max_pages_per_batch)
    except httpx.HTTPStatusError as exc:
        print(f"Trade backfill stopped with HTTP status {exc.response.status_code}.", file=sys.stderr)
        return 2
    except (httpx.RequestError, ValueError, OSError) as exc:
        print(f"Trade backfill stopped ({type(exc).__name__}).", file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
