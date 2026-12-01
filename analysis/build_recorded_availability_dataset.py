"""Build a pooled, price-only feasibility dataset on a recorded-availability clock."""

from __future__ import annotations

import argparse
from bisect import bisect_left
from collections import Counter, defaultdict
from contextlib import ExitStack
import csv
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import hashlib
from itertools import groupby
import io
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile

from sqlalchemy import create_engine, text
from sqlalchemy.exc import SQLAlchemyError


VERSION = "pooled_recorded_availability_v1"
PARTITIONS = ("train", "validation", "test")
HORIZONS = (12, 24)
GRID = timedelta(hours=6)
MAX_PRICE_AGE = timedelta(hours=24)
MIN_CONDITIONS = 20
UTC_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
FEATURES = ("price_at_cutoff", "price_age_hours")
CSV_FIELDS = (
    "row_id", "condition_ref", "token_id", "feature_cutoff_at", "source_data_cutoff_at",
    "price_effective_at", *FEATURES,
    *(field for h in HORIZONS for field in (f"probability_change_{h}h", f"target_observed_at_{h}h",
                                           f"target_available_at_{h}h")),
)
OUTPUT_ROOT = Path(__file__).resolve().parents[1] / "data_platform" / "runtime" / "verified-token-datasets"
CONDITION_ID = re.compile(r"0x[0-9a-f]{64}")
TOKEN_ID = re.compile(r"[1-9][0-9]{0,77}")


@dataclass(frozen=True)
class Trade:
    effective_at: datetime
    available_at: datetime | None
    price: Decimal
    source_id: int


def parse_time(value: str) -> datetime:
    return as_utc(datetime.fromisoformat(value))


def as_utc(stamp: datetime) -> datetime:
    if stamp.utcoffset() is None:
        raise ValueError("A UTC-aware source timestamp is required.")
    return stamp.astimezone(timezone.utc)


def grid_ceiling(stamp: datetime) -> datetime:
    steps, remainder = divmod(as_utc(stamp) - UTC_EPOCH, GRID)
    return UTC_EPOCH + (steps + bool(remainder)) * GRID


def build_token_rows(
    trades: list[Trade], split_start: datetime, split_end: datetime, source_end: datetime,
    *, include_split_end: bool = False,
):
    """Use only prices already available at each grid point. Match targets from the grid."""
    split_start, split_end, source_end = map(as_utc, (split_start, split_end, source_end))
    if split_start >= split_end:
        raise ValueError("The split must have positive duration.")
    known: list[Trade] = []
    for trade in trades:
        effective = as_utc(trade.effective_at)
        if trade.available_at is None:
            continue
        available = as_utc(trade.available_at)
        if not trade.price.is_finite() or not 0 <= trade.price <= 1 or available < effective:
            raise ValueError("A source trade has invalid recorded provenance or price.")
        if effective <= source_end:
            known.append(Trade(effective, available, trade.price, trade.source_id))
    if not known:
        return

    effective_order = sorted(known, key=lambda trade: (trade.effective_at, trade.source_id))
    available_order = sorted(known, key=lambda trade: (trade.available_at, trade.source_id))
    cutoff = grid_ceiling(max(split_start, available_order[0].available_at))
    last_possible = min(source_end, effective_order[-1].effective_at + MAX_PRICE_AGE)
    next_available = 0
    price: Trade | None = None
    while cutoff <= last_possible and (cutoff < split_end or include_split_end and cutoff == split_end):
        while next_available < len(available_order) and available_order[next_available].available_at < cutoff:
            candidate = available_order[next_available]
            next_available += 1
            if price is None or (candidate.effective_at, -candidate.source_id) > (price.effective_at, -price.source_id):
                price = candidate

        if price is not None and cutoff - price.effective_at <= MAX_PRICE_AGE:
            row = {
                "feature_cutoff_at": cutoff,
                "source_data_cutoff_at": price.available_at,
                "price_effective_at": price.effective_at,
                "price_at_cutoff": price.price,
                "price_age_hours": round((cutoff - price.effective_at).total_seconds() / 3600, 8),
            }
            for horizon in HORIZONS:
                start = cutoff + timedelta(hours=horizon)
                end = start + timedelta(hours=1)
                target = None
                if end <= source_end and end < split_end:
                    index = bisect_left(effective_order, start, key=lambda trade: trade.effective_at)
                    if index < len(effective_order):
                        candidate = effective_order[index]
                        if candidate.effective_at <= end and candidate.available_at < split_end:
                            target = candidate
                row[f"probability_change_{horizon}h"] = target.price - price.price if target else None
                row[f"target_observed_at_{horizon}h"] = target.effective_at if target else None
                row[f"target_available_at_{horizon}h"] = target.available_at if target else None
            yield row
        cutoff += GRID


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def load_membership(directory: Path) -> tuple[dict, dict, str]:
    """Read only group identity and cutoff metadata from the checksum-frozen source run."""
    manifest_bytes = (directory / "manifest.json").read_bytes()
    manifest = json.loads(manifest_bytes)
    boundaries = manifest["boundaries"]
    validation_start = parse_time(boundaries["validation_start"])
    test_start = parse_time(boundaries["test_start"])
    intervals = {}
    by_token = {}
    group_split = {}
    for split in PARTITIONS:
        meta = manifest["partitions"][split]
        path = directory / f"{split}.csv"
        raw = path.read_bytes()
        if meta["file"] != path.name or sha256(raw) != meta["sha256"]:
            raise ValueError("A frozen membership partition did not match its checksum.")
        intervals[split] = (
            parse_time(meta["first_cutoff_utc"]) if split == "train" else
            validation_start if split == "validation" else test_start,
            validation_start if split == "train" else test_start if split == "validation" else
            parse_time(meta["last_cutoff_utc"]) + timedelta(microseconds=1),
        )
        conditions = set()
        with io.StringIO(raw.decode("utf-8"), newline="") as source:
            records = csv.DictReader(source)
            count = 0
            for row in records:
                condition, token = row["condition_ref"], row["token_id"]
                if (
                    not CONDITION_ID.fullmatch(condition) or not TOKEN_ID.fullmatch(token) or int(token) >= 2**256
                    or group_split.setdefault(condition, split) != split
                    or by_token.setdefault(token, (condition, split)) != (condition, split)
                    or not intervals[split][0] <= parse_time(row["feature_cutoff_at"]) < intervals[split][1]
                ):
                    raise ValueError("The frozen token groups or chronological boundaries conflict.")
                conditions.add(condition)
                count += 1
            if count != meta["rows"] or len(conditions) != meta["conditions"]:
                raise ValueError("Frozen membership does not reconcile with its manifest.")
    if not by_token or not all(start < end for start, end in intervals.values()):
        raise ValueError("Frozen membership or interval is empty.")
    return by_token, intervals, sha256(manifest_bytes)


SOURCE_QUERY = text("""
    WITH tokens AS (SELECT jsonb_array_elements_text(CAST(:token_ids AS jsonb)) AS token_id)
    SELECT tokens.token_id, t.transaction_id, t.transaction_time, t.price,
           lower(btrim(t.outcome_label)) AS outcome,
           CASE WHEN isfinite(t.created_at) AND isfinite(r.collected_at)
                THEN greatest(t.transaction_time, t.created_at, r.collected_at)
           END AS available_at
    FROM tokens
    JOIN analytics.market_contract m ON m.external_market_ref = tokens.token_id
    JOIN analytics.platform p ON p.platform_id = m.platform_id AND lower(p.platform_name) = 'polymarket'
    JOIN analytics.transaction_fact t ON t.market_contract_id = m.market_contract_id AND t.platform_id = m.platform_id
    LEFT JOIN raw.api_payload r ON r.payload_id = t.raw_payload_id AND r.platform_id = t.platform_id
    WHERE t.transaction_type = 'trade' AND t.price BETWEEN 0 AND 1 AND isfinite(t.transaction_time)
      AND nullif(btrim(t.outcome_label), '') IS NOT NULL
      AND lower(btrim(t.outcome_label)) IN (lower(btrim(m.outcome_a_label)), lower(btrim(m.outcome_b_label)))
    ORDER BY tokens.token_id, t.transaction_time, t.transaction_id
""")
WATERMARK_QUERY = text("""
    SELECT max(t.transaction_time)
    FROM analytics.transaction_fact t
    JOIN analytics.platform p ON p.platform_id = t.platform_id AND lower(p.platform_name) = 'polymarket'
    JOIN raw.api_payload r ON r.payload_id = t.raw_payload_id AND r.platform_id = t.platform_id
    WHERE t.transaction_type = 'trade' AND t.price BETWEEN 0 AND 1
      AND isfinite(t.transaction_time) AND isfinite(t.created_at) AND isfinite(r.collected_at)
""")


def export_dataset(conn, directory: Path, membership, intervals, manifest_hash: str) -> dict:
    recorder = hashlib.sha256()
    source_end = conn.execute(WATERMARK_QUERY).scalar_one()
    if source_end is None:
        raise ValueError("The historical source has no recorded availability watermark.")
    inventory = Counter()
    rows_by_split = Counter()
    covered = {split: {h: set() for h in HORIZONS} for split in PARTITIONS}
    labeled = {split: Counter() for split in PARTITIONS}
    anchored = defaultdict(set)
    with ExitStack() as stack:
        writers = {}
        for split in PARTITIONS:
            target = directory / f"{split}.csv"
            descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            handle = stack.enter_context(os.fdopen(descriptor, "w", encoding="utf-8", newline=""))
            writer = csv.DictWriter(handle, CSV_FIELDS, lineterminator="\n")
            writer.writeheader()
            writers[split] = writer
        result = stack.enter_context(conn.execution_options(yield_per=5000).execute(
            SOURCE_QUERY, {"token_ids": json.dumps(sorted(membership))}
        ))
        for token, records in groupby(result.mappings(), key=lambda row: row["token_id"]):
            condition, split = membership[token]
            trades = []
            outcomes = set()
            inventory["tokens_with_source_trades"] += 1
            for record in records:
                trade = Trade(record["transaction_time"], record["available_at"], record["price"], record["transaction_id"])
                outcomes.add(record["outcome"])
                recorder.update((json.dumps([token, record["outcome"], trade.source_id, str(trade.effective_at),
                                             str(trade.available_at), str(trade.price)]) + "\n").encode())
                inventory["source_trades"] += 1
                inventory["trades_missing_provenance"] += trade.available_at is None
                trades.append(trade)
            if len(outcomes) != 1:
                raise ValueError("An exact token maps to inconsistent outcome sides in the source.")
            for row in build_token_rows(trades, *intervals[split], source_end):
                cutoff = row["feature_cutoff_at"]
                row_id = sha256(f"{VERSION}|{condition}|{token}|{cutoff.isoformat()}".encode())
                writers[split].writerow({"row_id": row_id, "condition_ref": condition, "token_id": token, **row})
                rows_by_split[split] += 1
                anchored[split].add(condition)
                for h in HORIZONS:
                    if row[f"probability_change_{h}h"] is not None:
                        covered[split][h].add(condition)
                        labeled[split][h] += 1

    partitions = {
        split: {
            "rows": rows_by_split[split],
            "conditions": len(anchored[split]),
            "cutoff_range": intervals[split],
            "coverage": {f"{h}h": {"rows": labeled[split][h], "conditions": len(covered[split][h])} for h in HORIZONS},
            "sha256": sha256((directory / f"{split}.csv").read_bytes()),
        }
        for split in PARTITIONS
    }
    return {
        "dataset_version": VERSION,
        "input_membership_manifest_sha256": manifest_hash,
        "input_trade_projection_sha256": recorder.hexdigest(),
        "builder_sha256": sha256(Path(__file__).read_bytes()),
        "global_source_effective_watermark": source_end,
        "membership_tokens": len(membership),
        "source_inventory": dict(inventory),
        "feature_columns": FEATURES,
        "grid_hours": 6,
        "maximum_price_age_hours": 24,
        "partitions": partitions,
        "minimum_conditions_per_horizon_split_feasibility": MIN_CONDITIONS,
        "coverage_feasibility": {
            f"{h}h": all(len(covered[split][h]) >= MIN_CONDITIONS for split in PARTITIONS) for h in HORIZONS
        },
        "training_approved": False,
    }


def build_dataset(database_url: str, source_run: Path, output_root: Path = OUTPUT_ROOT) -> tuple[Path, dict]:
    membership, intervals, manifest_hash = load_membership(source_run)
    output_root.mkdir(parents=True, exist_ok=True, mode=0o700)
    directory = Path(tempfile.mkdtemp(prefix="recorded-clock-", dir=output_root))
    engine = None
    try:
        engine = create_engine(database_url)
        with engine.connect().execution_options(isolation_level="REPEATABLE READ") as conn, conn.begin():
            conn.execute(text("SET TRANSACTION READ ONLY"))
            conn.execute(text("SET LOCAL TIME ZONE 'UTC'"))
            conn.execute(text("SET LOCAL enable_nestloop = off"))
            conn.execute(text("SET LOCAL statement_timeout = '120s'"))
            report = export_dataset(conn, directory, membership, intervals, manifest_hash)
        path = directory / "manifest.json"
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as out:
            json.dump(report, out, indent=2, sort_keys=True, default=str)
            out.write("\n")
    except BaseException:
        shutil.rmtree(directory)
        raise
    finally:
        if engine is not None:
            engine.dispose()
    return directory, report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-run", required=True, type=Path, help="Frozen verified-token historical run")
    parser.add_argument("--database-url", default=os.getenv("DATABASE_URL"))
    args = parser.parse_args()
    if not args.database_url:
        parser.error("Set DATABASE_URL or supply --database-url.")
    try:
        directory, report = build_dataset(args.database_url, args.source_run)
    except (OSError, ValueError, KeyError, TypeError, SQLAlchemyError) as exc:
        print(f"Recorded-availability build stopped ({type(exc).__name__}).", file=sys.stderr)
        return 2
    print(json.dumps({**report, "output_directory": str(directory)}, indent=2, sort_keys=True, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
