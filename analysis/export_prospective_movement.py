"""Export price-only prospective data after each frozen evaluation release."""

from __future__ import annotations

import argparse
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from contextlib import closing
import csv
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import json
import math
import os
from pathlib import Path
import sqlite3
import stat
import sys
import tempfile

if __package__:
    from .build_recorded_availability_dataset import as_utc, grid_ceiling, parse_time
else:
    from build_recorded_availability_dataset import as_utc, grid_ceiling, parse_time


SPLITS = ("validation", "holdout")
VERSION = "prospective_pooled_price_v1"
HORIZONS = (12, 24)
FEATURES = ("price_at_cutoff", "price_age_hours")
PROVENANCE_FIELDS = (
    "condition_ref", "token_id", "feature_cutoff_at", "source_data_cutoff_at", "price_effective_at",
)
CSV_FIELDS = (*PROVENANCE_FIELDS, *FEATURES, *(
    field for h in HORIZONS for field in (f"probability_change_{h}h", f"target_observed_at_{h}h",
                                         f"target_available_at_{h}h")
))


@dataclass(frozen=True)
class Price:
    effective_epoch: int
    first_seen_epoch: float
    price: Decimal


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def split_bounds(protocol: dict, split: str) -> tuple[datetime, datetime]:
    return tuple(parse_time(protocol[split][name]) for name in ("start_utc", "end_exclusive_utc"))


def release_at(protocol: dict, split: str) -> datetime:
    if split == "validation":
        return split_bounds(protocol, split)[1] + timedelta(hours=25)
    if split == "holdout":
        return parse_time(protocol["follow_up_through_utc"])
    raise ValueError("Unknown split.")


def check_release(protocol: dict, split: str, now: datetime, release_holdout: bool = False) -> datetime:
    if split == "holdout" and (not release_holdout or protocol["holdout_locked"] is not True):
        raise PermissionError("Holdout requires an explicit release.")
    release = release_at(protocol, split)
    if as_utc(now) < release:
        raise PermissionError(f"The {split} split opens at {release.isoformat()}.")
    return release


def complete_intervals(captures, lookback_minutes: int) -> list[tuple[int, int]]:
    """Merge only intervals from fully completed cohort polls."""
    if type(lookback_minutes) is not int or lookback_minutes <= 0:
        raise ValueError("Capture lookback must be a positive integer.")
    spans = []
    for started, summary in captures:
        batches = summary["batches"]
        if (
            type(batches) is int and batches > 0 and batches == summary["complete_lookback_batches"]
            and all(summary[key] == 0 for key in ("failed_batches", "page_limited_batches", "rejected_rows"))
        ):
            edge = math.floor(as_utc(started).timestamp())
            spans.append((edge - lookback_minutes * 60, edge))
    merged: list[tuple[int, int]] = []
    for left, right in sorted(spans):
        if merged and left <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], right))
        else:
            merged.append((left, right))
    return merged


def market_rows(prices, start, end, release, intervals, *, diagnostics=None):
    """Use available prices only. Leave targets blank when coverage or order is ambiguous."""
    start, end, release = map(as_utc, (start, end, release))
    if not start < end <= release:
        raise ValueError("The prediction interval must precede the release.")
    observed = defaultdict(dict)
    first_seen = []
    observed_until = release.timestamp()
    for price in prices:
        if (
            type(price.effective_epoch) is not int or not math.isfinite(price.first_seen_epoch)
            or price.first_seen_epoch < price.effective_epoch
            or not price.price.is_finite() or not 0 <= price.price <= 1
        ):
            raise ValueError("Price observation is invalid.")
        if price.first_seen_epoch >= observed_until:
            continue
        first_seen.append(price)
        values = observed[price.effective_epoch]
        values[price.price] = min(values.get(price.price, price.first_seen_epoch), price.first_seen_epoch)
    first_seen.sort(key=lambda p: (p.first_seen_epoch, p.effective_epoch, p.price))
    effective_order = sorted(observed)
    interval_starts = [left for left, _ in intervals]
    diagnostics = Counter() if diagnostics is None else diagnostics
    cutoff = grid_ceiling(start)
    next_price = 0
    newest_second = None
    available_values = {}
    while cutoff < end:
        diagnostics["cutoffs_considered"] += 1
        epoch = int(cutoff.timestamp())
        while next_price < len(first_seen) and first_seen[next_price].first_seen_epoch < epoch:
            price = first_seen[next_price]
            next_price += 1
            if newest_second is None or price.effective_epoch > newest_second:
                newest_second, available_values = price.effective_epoch, {}
            if price.effective_epoch == newest_second:
                available_values.setdefault(price.price, price.first_seen_epoch)
        if newest_second is None:
            diagnostics["feature_missing"] += 1
        elif epoch - newest_second > 24 * 3600:
            diagnostics["feature_stale"] += 1
        elif len(available_values) != 1:
            diagnostics["feature_ambiguous"] += 1
        else:
            value, recorded = next(iter(available_values.items()))
            row = {
                "feature_cutoff_at": cutoff,
                "source_data_cutoff_at": datetime.fromtimestamp(recorded, timezone.utc),
                "price_effective_at": datetime.fromtimestamp(newest_second, timezone.utc),
                "price_at_cutoff": value,
                "price_age_hours": round((epoch - newest_second) / 3600, 8),
            }
            for h in HORIZONS:
                lower, upper = epoch + h * 3600, epoch + (h + 1) * 3600
                interval = bisect_right(interval_starts, lower) - 1
                target = None
                if interval < 0 or intervals[interval][1] < upper or upper >= observed_until:
                    diagnostics[f"target_polling_gap_{h}h"] += 1
                else:
                    index = bisect_left(effective_order, lower)
                    if index == len(effective_order) or effective_order[index] > upper:
                        diagnostics[f"target_missing_{h}h"] += 1
                    else:
                        second = effective_order[index]
                        values = observed[second]
                        if len(values) != 1:
                            diagnostics[f"target_ambiguous_{h}h"] += 1
                        else:
                            target_value, target_seen = next(iter(values.items()))
                            target = (target_value - value, datetime.fromtimestamp(second, timezone.utc),
                                      datetime.fromtimestamp(target_seen, timezone.utc))
                delta, effective, known = target or (None, None, None)
                row[f"probability_change_{h}h"] = delta
                row[f"target_observed_at_{h}h"] = effective
                row[f"target_available_at_{h}h"] = known
            yield row
        cutoff += timedelta(hours=6)


def read_private(path: Path) -> bytes:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as source:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
            raise ValueError("Run inputs must be owner-only regular files.")
        return source.read()


def load_run(run):
    if not run.is_dir() or run.stat().st_mode & 0o077:
        raise ValueError("The source must be an owner-only run directory.")
    protocol_bytes = read_private(run / "protocol.json")
    enrollment_bytes = read_private(run / "enrollment.json")
    protocol, enrollment = json.loads(protocol_bytes), json.loads(enrollment_bytes)
    planned, frozen = parse_time(protocol["planned_at_utc"]), parse_time(enrollment["frozen_at_utc"])
    validation, validation_end = split_bounds(protocol, "validation")
    holdout, holdout_end = split_bounds(protocol, "holdout")
    if (
        enrollment["protocol_sha256"] != sha256(protocol_bytes)
        or enrollment["capture_code_sha256"] != sha256(read_private(run / "capture.py"))
        or not planned <= frozen < validation < validation_end < release_at(protocol, "validation") <= holdout < holdout_end
        or release_at(protocol, "holdout") < holdout_end + timedelta(hours=25)
        or protocol["stride_hours"] != 6 or protocol["price_max_age_hours"] != 24
        or protocol["target_windows_hours"] != [[12, 13], [24, 25]]
    ):
        raise ValueError("The frozen capture protocol or enrollment does not reconcile.")

    markets = enrollment["markets"]
    event_ids, token_ids = set(), set()
    split_counts = Counter()
    for condition, value in markets.items():
        market_tokens, event, split = value["tokens"], value["event"], value["split"]
        if (
            split not in SPLITS or event in event_ids or len(market_tokens) != 2
            or token_ids.intersection(market_tokens)
            or any(meta["condition_id"] != condition for meta in market_tokens.values())
            or {meta["outcome_index"] for meta in market_tokens.values()} != {0, 1}
        ):
            raise ValueError("Frozen market, event, or token membership is invalid.")
        split_counts[split] += 1
        event_ids.add(event)
        token_ids.update(market_tokens)
    if not all(split_counts[s] and split_counts[s] == enrollment["selection"][s]["verified"] for s in SPLITS):
        raise ValueError("Frozen split counts do not reconcile.")
    return protocol, markets, sha256(protocol_bytes), sha256(enrollment_bytes)


def open_ledger(run):
    path = run / "prices.sqlite"
    if path.is_symlink() or not path.is_file() or path.stat().st_mode & 0o077:
        raise ValueError("The price ledger must be an owner-only regular file.")
    return sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)


def capture_status(conn, protocol, markets, release=None):
    if release is None:
        rows = conn.execute("SELECT started_utc, summary_json FROM captures ORDER BY started_utc").fetchall()
    else:
        rows = conn.execute(
            "SELECT started_utc, summary_json FROM captures WHERE started_utc < ? ORDER BY started_utc",
            (release.isoformat(),),
        ).fetchall()
    parsed = [(parse_time(started), json.loads(counts)) for started, counts in rows]
    expected = math.ceil(len(markets) / protocol["capture"]["batch_conditions"])
    if any(summary["batches"] != expected for _, summary in parsed):
        raise ValueError("A capture was recorded against a different cohort size.")
    intervals = complete_intervals(parsed, protocol["capture"]["lookback_minutes"])
    return intervals, {
        "capture_count": len(rows),
        "last_capture_started_utc": rows[-1][0] if rows else None,
        "complete_poll_intervals": [[datetime.fromtimestamp(t, timezone.utc).isoformat() for t in pair]
                                    for pair in intervals],
        "capture_summary_sha256": sha256(json.dumps(rows, separators=(",", ":")).encode()),
    }


def write_private(path: Path, payload: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(payload)


def write_split(run, output, protocol, markets, split, release, protocol_hash, enrollment_hash):
    start, end = split_bounds(protocol, split)
    selected = {token: condition for condition, market in markets.items() if market["split"] == split
                for token in market["tokens"]}
    projection = hashlib.sha256()
    diagnostics = Counter()
    label_rows = Counter()
    labels = {h: set() for h in HORIZONS}
    total_rows = 0
    # Load only the requested split, using one SQLite snapshot while collection continues.
    with closing(open_ledger(run)) as conn:
        conn.execute("BEGIN")
        intervals, status = capture_status(conn, protocol, markets, release)
        path = output / "movement.csv"
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as stream:
            writer = csv.DictWriter(stream, CSV_FIELDS, lineterminator="\n")
            writer.writeheader()
            for token, condition in sorted(selected.items()):
                prices = []
                source_rows = conn.execute(
                    """SELECT effective_epoch, first_seen_utc, price, tx_hash FROM prices
                       WHERE token_id = ? AND first_seen_utc < ?
                       ORDER BY effective_epoch, first_seen_utc, price, tx_hash""",
                    (token, release.isoformat()),
                )
                for effective, first_seen, price, tx in source_rows:
                    projection.update((json.dumps([token, effective, first_seen, price, tx]) + "\n").encode())
                    prices.append(Price(effective, parse_time(first_seen).timestamp(), Decimal(price)))
                for row in market_rows(prices, start, end, release, intervals, diagnostics=diagnostics):
                    writer.writerow({"condition_ref": condition, "token_id": token, **row})
                    total_rows += 1
                    for h in HORIZONS:
                        if row[f"probability_change_{h}h"] is not None:
                            label_rows[h] += 1
                            labels[h].add(condition)
    report = {
        "dataset_version": VERSION, "split": split, "release_utc": release.isoformat(),
        "protocol_sha256": protocol_hash, "enrollment_sha256": enrollment_hash,
        "exporter_sha256": sha256(Path(__file__).read_bytes()),
        "split_price_projection_sha256": projection.hexdigest(),
        "feature_columns": FEATURES, "rows": total_rows, "movement_csv_sha256": sha256(path.read_bytes()),
        "minimum_target_markets": protocol["minimum_target_markets_per_split_horizon"],
        "target_coverage": {f"{h}h": {"rows": label_rows[h], "conditions": len(labels[h]),
                                      "meets_floor": len(labels[h]) >= protocol["minimum_target_markets_per_split_horizon"]}
                            for h in HORIZONS},
        "diagnostics": dict(diagnostics), "polling": status, "training_approved": False,
    }
    write_private(output / "manifest.json", (json.dumps(report, indent=2, sort_keys=True) + "\n").encode())
    return report


def export_split(run, protocol, markets, split, release, protocol_hash, enrollment_hash):
    with tempfile.TemporaryDirectory(prefix=f".pending-{split}-", dir=run) as pending:
        staged = Path(pending)
        report = write_split(run, staged, protocol, markets, split, release, protocol_hash, enrollment_hash)
        output = run / staged.name.replace(".pending-", "export-", 1)
        staged.rename(output)
    return {**report, "output_directory": str(output)}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-dir", required=True, type=Path)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--status", action="store_true", help="Read operational capture summaries only.")
    mode.add_argument("--split", choices=SPLITS)
    parser.add_argument("--release-holdout", action="store_true")
    parser.add_argument("--enrollment-sha256", help="Pinned enrollment checksum, required for export.")
    args = parser.parse_args()
    try:
        run = args.run_dir.resolve()
        protocol, markets, protocol_hash, enrollment_hash = load_run(run)
        if args.status:
            with closing(open_ledger(run)) as conn:
                _, summary = capture_status(conn, protocol, markets)
            summary["split_release_utc"] = {split: release_at(protocol, split).isoformat() for split in SPLITS}
        else:
            release = check_release(protocol, args.split, datetime.now(timezone.utc), args.release_holdout)
            if not args.enrollment_sha256 or args.enrollment_sha256 != enrollment_hash:
                raise ValueError("Supply the pinned enrollment checksum for this run.")
            summary = export_split(run, protocol, markets, args.split, release, protocol_hash, enrollment_hash)
    except PermissionError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except (OSError, RuntimeError, ValueError, KeyError, TypeError, InvalidOperation, sqlite3.Error) as exc:
        print(f"Prospective export stopped ({type(exc).__name__}).", file=sys.stderr)
        return 2
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
