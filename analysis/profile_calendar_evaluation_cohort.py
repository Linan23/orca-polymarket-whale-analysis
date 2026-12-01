"""Collect a bounded public trade cohort in two prespecified calendar periods."""

from __future__ import annotations

import argparse
from bisect import bisect_left
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
import csv
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import sys
import tempfile

import httpx

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from analysis import backfill_verified_token_targets as feed
from analysis import profile_verified_token_cohort as cohort
from data_platform.services.research_categories import classify_research_category


CATALOG = "https://gamma-api.polymarket.com/markets/keyset"
PERIODS = {
    "validation": ("2026-10-05", "2026-10-12"),
    "holdout": ("2026-11-02", "2026-11-09"),
}
MULTIWEEK_PERIODS = {
    "validation": ("2026-09-07", "2026-09-21", "2026-09-28"),
    "holdout": ("2026-10-12", "2026-10-26", "2026-11-09"),
}
OUTPUT_ROOT = ROOT_DIR / "data_platform" / "runtime" / "calendar-evaluation"
BUCKET_SECONDS = 6 * 3600
HORIZONS = (12, 24)
RESEARCH_CATEGORIES = ("politics", "crypto", "finance", "technology", "geopolitics")
MIN_DISTINCT_CONDITIONS = 20


def utc_date(value: str) -> datetime:
    return datetime.fromisoformat(value).replace(tzinfo=timezone.utc)


def iso_time(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        timestamp = datetime.fromisoformat(value)
    except ValueError:
        return None
    return timestamp if timestamp.utcoffset() is not None else None


def catalog_rows(client, end: datetime, *, scoped: bool = False) -> tuple[list[dict], int]:
    """Read a bounded frame across separate scheduled-end dates."""
    rows = []
    truncated_strata = 0
    for day in (range(2, 9) if scoped else (2, 4, 6)):
        for state in ("true", "false"):
            lower = end + timedelta(days=day)
            params = {
                "closed": state, "limit": 100, "include_tag": "true",
                "end_date_min": lower.isoformat(),
                "end_date_max": (lower + timedelta(days=1, seconds=-1)).isoformat(),
            }
            seen = set()
            for _ in range(3):
                response = client.get(CATALOG, params=params)
                response.raise_for_status()
                data = response.json()
                values = data.get("markets") if isinstance(data, dict) else None
                if not isinstance(values, list) or any(not isinstance(row, dict) for row in values):
                    raise ValueError("Unexpected catalog page.")
                rows.extend(values)
                cursor = data.get("next_cursor")
                if cursor is None:
                    break
                if not isinstance(cursor, str) or not cursor or cursor in seen or not values:
                    raise ValueError("Catalog cursor did not advance.")
                seen.add(cursor)
                params["after_cursor"] = cursor
            else:
                truncated_strata += 1
    return rows, truncated_strata


def select_markets(
    rows: list[dict], period_start: datetime, period_end: datetime, sample_size: int,
    *, scoped: bool = False, categories: tuple[str, ...] = RESEARCH_CATEGORIES,
) -> list[dict]:
    candidates = {}
    conflicts = set()
    for row in rows:
        condition = cohort.normalized_condition(row.get("conditionId"))
        start, end = iso_time(row.get("startDate")), iso_time(row.get("endDate"))
        events = row.get("events")
        if not (
            condition and start and end and start <= period_start
            and end >= period_end + timedelta(hours=25)
            and isinstance(events, list) and len(events) == 1 and isinstance(events[0], dict)
        ):
            continue
        event_id = str(events[0].get("id") or "")
        if not event_id.isascii() or not event_id.isdecimal():
            continue
        outcomes, tokens = row.get("outcomes"), row.get("clobTokenIds")
        try:
            outcomes = json.loads(outcomes) if isinstance(outcomes, str) else outcomes
            tokens = json.loads(tokens) if isinstance(tokens, str) else tokens
        except ValueError:
            continue
        if not (
            isinstance(outcomes, list) and isinstance(tokens, list) and len(tokens) == len(outcomes) == 2
            and all(cohort.valid_token_id(token) for token in tokens) and len(set(tokens)) == 2
        ):
            continue
        labels = [cohort.normalized_outcome(label) for label in outcomes]
        if not all(labels) or len(set(labels)) != 2:
            continue
        raw_tags = row.get("tags")
        raw_tags = raw_tags if isinstance(raw_tags, list) else []
        tags = [tag.get("label") for tag in raw_tags if isinstance(tag, dict) and tag.get("label")]
        result = classify_research_category(
            title=row.get("question"), description=row.get("description"), tags=tags,
        )
        candidate = {
            "condition_id": condition, "event_id": event_id, "tokens": dict(zip(tokens, labels)),
            "provisional_category": result.category or result.status,
        }
        if condition in candidates and candidate != candidates[condition]:
            conflicts.add(condition)
        candidates[condition] = candidate

    ordered = sorted(
        (row for key, row in candidates.items() if key not in conflicts),
        key=lambda row: hashlib.sha256(("calendar-cohort-v1/" + row["condition_id"]).encode()).hexdigest(),
    )
    if scoped:
        strata = {
            category: [row for row in ordered if row["provisional_category"] == category]
            for category in categories
        }
        # Round-robin over the available categories without using trade coverage.
        ordered = [
            strata[category][index]
            for index in range(max(map(len, strata.values())))
            for category in categories
            if index < len(strata[category])
        ]
    seen_events = set()
    selected = []
    for row in ordered:
        if row["event_id"] not in seen_events:
            selected.append(row)
            seen_events.add(row["event_id"])
        if len(selected) == sample_size:
            break
    return selected


def measure_token(trades, start: datetime, end: datetime, complete: bool, oldest: int | None) -> dict:
    counts = dict.fromkeys(("anchors", "matched_12h", "matched_24h", "matched_both"), 0)
    times = sorted({trade[1] for trade in trades})
    earliest_by_bucket = {}
    for stamp in times:
        if start.timestamp() <= stamp < end.timestamp():
            bucket = stamp // BUCKET_SECONDS * BUCKET_SECONDS
            if complete or (oldest is not None and bucket > oldest):
                earliest_by_bucket.setdefault(bucket, stamp)
    for anchor in earliest_by_bucket.values():
        counts["anchors"] += 1
        found = []
        for horizon in HORIZONS:
            lower = anchor + horizon * 3600
            index = bisect_left(times, lower)
            matched = index < len(times) and times[index] <= lower + 3600
            counts[f"matched_{horizon}h"] += matched
            found.append(matched)
        counts["matched_both"] += all(found)
    return counts


def collect_period(client, selected, start, end, max_pages):
    token_ids = [token for market in selected for token in market["tokens"]]
    official = cohort.official_token_rows(client, token_ids)
    verified = {}
    market_by_id = {}
    for market in selected:
        condition = market["condition_id"]
        pairs = {}
        for index, (token, outcome) in enumerate(market["tokens"].items()):
            rows = official.get(token, [])
            status, canonical = cohort.verify_token(
                {"token_id": token, "condition_ref": condition, "outcome": outcome, "outcome_index": index},
                rows,
            )
            if status == "verified" and canonical == condition:
                pairs[token] = rows[0]
        if len(pairs) == 2:
            market_by_id[condition] = market
            verified.update(pairs)
    conditions = list(market_by_id)
    batches = [conditions[offset : offset + 4] for offset in range(0, len(conditions), 4)]
    dataset = set()
    membership = []
    counts = Counter()
    by_category = defaultdict(Counter)
    upper = int((end + timedelta(hours=25)).timestamp())

    def process(batch):
        raw, complete, oldest = feed.fetch_condition_batch(client, batch, int(start.timestamp()), max_pages)
        window = defaultdict(set)
        expected = {token: verified[token] for condition in batch for token in market_by_id[condition]["tokens"]}
        for row in raw:
            if row["timestamp"] <= upper:
                record = feed.normalize_trade(row, expected)
                if record is not None:
                    window[record[0]].add(record)
        return batch, complete, oldest, window

    with ThreadPoolExecutor(max_workers=3) as pool:
        for batch, complete, oldest, window in pool.map(process, batches):
            counts["complete_batches" if complete else "page_limited_batches"] += 1
            for condition in batch:
                market = market_by_id[condition]
                category = market["provisional_category"]
                by_category[category]["verified_conditions"] += 1
                condition_totals = Counter()
                for token in market["tokens"]:
                    trades = window[token]
                    dataset.update((condition, *record) for record in trades)
                    membership.append((
                        condition, market["event_id"], token, market["tokens"][token],
                        category, complete, oldest,
                    ))
                    condition_totals.update(measure_token(trades, start, end, complete, oldest))
                counts.update(condition_totals)
                for metric, value in condition_totals.items():
                    counts[f"conditions_with_{metric}"] += value > 0
                    by_category[category][f"conditions_with_{metric}"] += value > 0
    return sorted(dataset), sorted(membership), {
        "selected_conditions": len(selected),
        "verified_conditions": len(conditions),
        "verification_exclusions": len(selected) - len(conditions),
        "collected_unique_trade_records": len(dataset),
        **counts,
        "provisional_categories": dict(by_category),
    }


def evaluation_weeks(multiweek: bool) -> list[tuple[str, str, datetime, datetime]]:
    if not multiweek:
        return [(split, split, utc_date(first), utc_date(last)) for split, (first, last) in PERIODS.items()]
    weeks = [
        (f"{split}-{first}", split, utc_date(first), utc_date(first) + timedelta(days=7))
        for split, starts in MULTIWEEK_PERIODS.items()
        for first in starts
    ]
    validation_end = max(end for _, split, _, end in weeks if split == "validation")
    holdout_start = min(start for _, split, start, _ in weeks if split == "holdout")
    if validation_end + timedelta(hours=25) >= holdout_start:
        raise ValueError("Validation follow-up crosses the holdout boundary.")
    return weeks


def summarize_support(summaries: dict, minimum: int = MIN_DISTINCT_CONDITIONS) -> dict:
    """Count matched conditions by split/category/horizon after global deduplication."""
    if minimum < 1:
        raise ValueError("The coverage floor must be positive.")
    counts = {
        split: {category: {f"{horizon}h": 0 for horizon in HORIZONS} for category in RESEARCH_CATEGORIES}
        for split in ("validation", "holdout")
    }
    for week in summaries.values():
        split = week["split"]
        for category, metrics in week["provisional_categories"].items():
            if category in counts[split]:
                for horizon in HORIZONS:
                    counts[split][category][f"{horizon}h"] += metrics.get(f"conditions_with_matched_{horizon}h", 0)
    deficient = [
        {"split": split, "category": category, "horizon": horizon, "distinct_conditions": count,
         "additional_conditions_needed": minimum - count}
        for split, categories in counts.items()
        for category, horizons in categories.items()
        for horizon, count in horizons.items()
        if count < minimum
    ]
    return {
        "minimum_distinct_conditions_per_split_category_horizon": minimum,
        "distinct_conditions": counts,
        "deficient_strata": deficient,
        "passed": not deficient,
        "category_status": "provisional",
    }


def run(sample_size, max_pages, *, scoped=False, multiweek=False):
    summaries = {}
    outputs = {}
    mappings = {}
    previous_events = set()
    previous_conditions = set()
    with httpx.Client(timeout=25) as client:
        for name, split, start, end in evaluation_weeks(multiweek):
            catalog, truncated = catalog_rows(client, end, scoped=scoped)
            eligible = [
                row for row in catalog
                if not any(str(event.get("id")) in previous_events for event in row.get("events") or []
                           if isinstance(event, dict))
                and cohort.normalized_condition(row.get("conditionId")) not in previous_conditions
            ]
            selected = select_markets(eligible, start, end, sample_size, scoped=scoped)
            previous_events.update(row["event_id"] for row in selected)
            previous_conditions.update(row["condition_id"] for row in selected)
            outputs[name], mappings[name], summaries[name] = collect_period(client, selected, start, end, max_pages)
            summaries[name].update({
                "split": split,
                "cutoff_start_utc": start.isoformat(), "cutoff_end_exclusive_utc": end.isoformat(),
                "catalog_rows_scanned": len(catalog), "page_limited_catalog_strata": truncated,
            })

    if not OUTPUT_ROOT.resolve().is_relative_to(ROOT_DIR / "data_platform" / "runtime"):
        raise ValueError("Collection output must stay in the ignored runtime directory.")
    OUTPUT_ROOT.mkdir(parents=True, exist_ok=True, mode=0o700)
    directory = Path(tempfile.mkdtemp(prefix="calendar-", dir=OUTPUT_ROOT))
    for name, records in outputs.items():
        path = directory / f"{name}_trades.csv"
        with path.open("x", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            writer.writerow(("condition_id", "token_id", "trade_epoch_seconds", "price", "transaction_hash"))
            writer.writerows(records)
        path.chmod(0o600)
        summaries[name]["trade_sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
        membership = directory / f"{name}_tokens.csv"
        with membership.open("x", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            writer.writerow((
                "condition_id", "event_id", "token_id", "outcome", "provisional_category",
                "complete_through_period_start", "oldest_page_trade_epoch_seconds",
            ))
            writer.writerows(mappings[name])
        membership.chmod(0o600)
        summaries[name]["token_mapping_sha256"] = hashlib.sha256(membership.read_bytes()).hexdigest()
    report = {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "collector_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "max_pages_per_trade_batch": max_pages,
        "requested_conditions_per_period": sample_size,
        "schedule": "six_week_coverage_pilot" if multiweek else "two_week_coverage_pilot",
        "sampling_policy": "provisional_category_round_robin" if scoped else "unstratified_metadata_sample",
        "training_approved": False,
        "partitions": summaries,
        "coverage_gate": summarize_support(summaries),
        "scope": "trade coverage in a bounded catalog sample; category labels provisional",
    }
    manifest = directory / "manifest.json"
    manifest.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    manifest.chmod(0o600)
    return {**report, "output_directory": str(directory)}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--conditions-per-period", type=int, choices=range(1, 101), default=48, metavar="1..100")
    parser.add_argument("--max-pages-per-batch", type=int, choices=range(1, 41), default=12, metavar="1..40")
    parser.add_argument("--research-scope", action="store_true",
                        help="Balance selection over the five provisional research categories.")
    parser.add_argument("--multiweek", action="store_true",
                        help="Collect three fixed UTC weeks per split under the research scope.")
    parser.add_argument("--require-coverage", action="store_true",
                        help="Exit with status 1 when any split, category or horizon misses the coverage floor.")
    args = parser.parse_args()
    try:
        report = run(args.conditions_per_period, args.max_pages_per_batch,
                     scoped=args.research_scope or args.multiweek, multiweek=args.multiweek)
    except httpx.HTTPStatusError as exc:
        print(f"Calendar cohort stopped with HTTP status {exc.response.status_code}.", file=sys.stderr)
        return 2
    except (httpx.RequestError, ValueError, OSError) as exc:
        print(f"Calendar cohort stopped ({type(exc).__name__}).", file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2, sort_keys=True))
    return int(args.require_coverage and not report["coverage_gate"]["passed"])


if __name__ == "__main__":
    raise SystemExit(main())
