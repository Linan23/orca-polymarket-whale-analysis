"""Supplement the six-week cohort with targeted public category searches."""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import csv
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import sys
import tempfile

import httpx

if __package__:
    from . import profile_calendar_evaluation_cohort as calendar
    from . import profile_verified_token_cohort as tokens
else:
    import profile_calendar_evaluation_cohort as calendar
    import profile_verified_token_cohort as tokens


TAG_ENDPOINT = "https://gamma-api.polymarket.com/tags/slug"
TAG_SLUGS = {
    "crypto": ("crypto", "bitcoin", "ethereum"),
    "finance": ("finance", "economy", "business"),
    "technology": ("technology", "tech", "ai"),
    "geopolitics": ("geopolitics", "world"),
}
TOKEN_FIELDS = (
    "condition_id", "event_id", "token_id", "outcome", "provisional_category",
    "complete_through_period_start", "oldest_page_trade_epoch_seconds",
)
TRADE_FIELDS = ("condition_id", "token_id", "trade_epoch_seconds", "price", "transaction_hash")


def resolve_tag_ids(client, slugs: tuple[str, ...]) -> dict[str, int]:
    resolved = {}
    for slug in slugs:
        response = client.get(f"{TAG_ENDPOINT}/{slug}")
        response.raise_for_status()
        row = response.json()
        if not isinstance(row, dict) or row.get("slug") != slug:
            raise ValueError("The official tag response did not match its requested slug.")
        tag_id = str(row.get("id"))
        if not tag_id.isascii() or not tag_id.isdecimal() or int(tag_id) < 1:
            raise ValueError("The official tag ID was invalid.")
        resolved[slug] = int(tag_id)
    return resolved


def targeted_catalog(
    client, end: datetime, tag_ids: dict[str, int], page_cap: int = 3, *,
    min_end_days: int = 2, max_end_days: int = 30,
) -> tuple[list[dict], int]:
    """Read one bounded cursor sequence per tag and catalog state."""
    if page_cap < 1 or not 2 <= min_end_days <= max_end_days:
        raise ValueError("The catalog page cap or end-date range is invalid.")
    strata = [(tag, state) for tag in sorted(set(tag_ids.values())) for state in ("true", "false")]

    def fetch(stratum):
        tag, state = stratum
        lower, upper = end + timedelta(days=min_end_days), end + timedelta(days=max_end_days)
        params = {
            "tag_id": tag, "closed": state, "limit": 100, "include_tag": "true",
            "end_date_min": lower.isoformat(), "end_date_max": upper.isoformat(),
        }
        rows = []
        seen = set()
        for _ in range(page_cap):
            response = client.get(calendar.CATALOG, params=params)
            response.raise_for_status()
            data = response.json()
            page = data.get("markets") if isinstance(data, dict) else None
            if not isinstance(page, list) or any(not isinstance(row, dict) for row in page):
                raise ValueError("The targeted catalog returned a malformed page.")
            for row in page:
                stamp = calendar.iso_time(row.get("endDate"))
                if stamp and lower <= stamp <= upper:
                    rows.append(row)
            cursor = data.get("next_cursor")
            if cursor is None:
                return rows, False
            if not isinstance(cursor, str) or not cursor or cursor in seen or not page:
                raise ValueError("The targeted catalog cursor did not advance.")
            seen.add(cursor)
            params = {**params, "after_cursor": cursor}
        return rows, True

    rows = []
    truncated = 0
    with ThreadPoolExecutor(max_workers=3) as pool:
        for result, capped in pool.map(fetch, strata):
            rows.extend(result)
            truncated += capped
    return rows, truncated


def load_baseline(path: Path) -> tuple[dict, set[str], set[str], str]:
    directory = path.resolve()
    if not directory.is_relative_to(calendar.OUTPUT_ROOT.resolve()):
        raise ValueError("Use a local calendar-evaluation run as the baseline.")
    raw = (directory / "manifest.json").read_bytes()
    report = json.loads(raw)
    expected = calendar.evaluation_weeks(True)
    weeks = report["partitions"]
    if report.get("schedule") != "six_week_coverage_pilot" or set(weeks) != {w[0] for w in expected}:
        raise ValueError("The baseline is not the six-week coverage run.")
    events, conditions = set(), set()
    for name, split, start, end in expected:
        summary = weeks[name]
        if (summary["split"], summary["cutoff_start_utc"], summary["cutoff_end_exclusive_utc"]) != (
            split, start.isoformat(), end.isoformat(),
        ):
            raise ValueError("The baseline evaluation boundaries drifted.")
        for suffix, key in (("tokens", "token_mapping_sha256"), ("trades", "trade_sha256")):
            artifact = directory / f"{name}_{suffix}.csv"
            if hashlib.sha256(artifact.read_bytes()).hexdigest() != summary[key]:
                raise ValueError("A baseline artifact does not match its checksum.")
        with (directory / f"{name}_tokens.csv").open(newline="", encoding="utf-8") as handle:
            members = list(csv.DictReader(handle))
        week_events = {row["event_id"] for row in members}
        week_conditions = {row["condition_id"] for row in members}
        if len(week_events) != len(week_conditions) or len(week_conditions) != summary["verified_conditions"]:
            raise ValueError("Baseline membership does not reconcile.")
        if events & week_events or conditions & week_conditions:
            raise ValueError("Baseline membership overlaps across weeks.")
        events.update(week_events)
        conditions.update(week_conditions)
    return report, events, conditions, hashlib.sha256(raw).hexdigest()


def combine_support(base_summaries: dict, additions: dict, minimum: int = calendar.MIN_DISTINCT_CONDITIONS) -> dict:
    """Summarize the original and supplemental weeks after enrollment deduplication."""
    if not set(additions) <= set(base_summaries) or any(
        addition["split"] != base_summaries[week]["split"] for week, addition in additions.items()
    ):
        raise ValueError("Supplemental weeks must match the frozen split assignment.")
    combined = {("base", week): summary for week, summary in base_summaries.items()}
    combined.update({("supplement", week): summary for week, summary in additions.items()})
    return calendar.summarize_support(combined, minimum)


def remaining_markets(rows: list[dict], events: set[str], conditions: set[str]) -> list[dict]:
    return [
        row for row in rows
        if tokens.normalized_condition(row.get("conditionId")) not in conditions
        and isinstance(row.get("events"), list)
        and not any(isinstance(event, dict) and str(event.get("id")) in events for event in row["events"])
    ]


def write_csv(path: Path, fields: tuple[str, ...], records: list[tuple]) -> str:
    with path.open("x", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(fields)
        writer.writerows(records)
    path.chmod(0o600)
    return hashlib.sha256(path.read_bytes()).hexdigest()


def run(baseline_path: Path, per_category: int, trade_pages: int) -> dict:
    baseline, events, conditions, baseline_hash = load_baseline(baseline_path)
    summaries, outputs = {}, {}
    with httpx.Client(timeout=25) as client:
        official_tags = {category: resolve_tag_ids(client, slugs) for category, slugs in TAG_SLUGS.items()}
        for week, split, start, end in calendar.evaluation_weeks(True):
            selected, catalog_audit = [], {}
            for category, tags in official_tags.items():
                catalog, capped = targeted_catalog(client, end, tags)
                remaining = remaining_markets(catalog, events, conditions)
                picked = calendar.select_markets(remaining, start, end, per_category, scoped=True, categories=(category,))
                selected.extend(picked)
                events.update(row["event_id"] for row in picked)
                conditions.update(row["condition_id"] for row in picked)
                catalog_audit[category] = {
                    "catalog_rows": len(catalog), "page_limited_catalog_strata": capped,
                    "selected_conditions": len(picked),
                }
            trades, membership, summary = calendar.collect_period(client, selected, start, end, trade_pages)
            outputs[week] = (trades, membership)
            summaries[week] = {
                **summary, "split": split,
                "cutoff_start_utc": start.isoformat(), "cutoff_end_exclusive_utc": end.isoformat(),
                "targeted_catalog": catalog_audit,
            }

    directory = Path(tempfile.mkdtemp(prefix="targeted-", dir=calendar.OUTPUT_ROOT))
    for week, (trades, membership) in outputs.items():
        summaries[week]["trade_sha256"] = write_csv(directory / f"{week}_trades.csv", TRADE_FIELDS, trades)
        summaries[week]["token_mapping_sha256"] = write_csv(
            directory / f"{week}_tokens.csv", TOKEN_FIELDS, membership,
        )
    report = {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "baseline_manifest_sha256": baseline_hash,
        "collector_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "baseline_coverage_gate": baseline["coverage_gate"],
        "coverage_gate": combine_support(baseline["partitions"], summaries),
        "partitions": summaries,
        "official_catalog_tags": official_tags,
        "conditions_per_category_per_week_cap": per_category,
        "max_pages_per_trade_batch": trade_pages,
        "training_approved": False,
    }
    path = directory / "manifest.json"
    path.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    path.chmod(0o600)
    return {**report, "output_directory": str(directory)}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("baseline", type=Path)
    parser.add_argument("--conditions-per-category-week", type=int, choices=range(1, 41), default=20, metavar="1..40")
    parser.add_argument("--max-pages-per-batch", type=int, choices=range(1, 41), default=20, metavar="1..40")
    args = parser.parse_args()
    try:
        report = run(args.baseline, args.conditions_per_category_week, args.max_pages_per_batch)
    except httpx.HTTPStatusError as exc:
        print(f"Targeted cohort stopped with HTTP status {exc.response.status_code}.", file=sys.stderr)
        return 2
    except (httpx.RequestError, ValueError, OSError, KeyError, TypeError) as exc:
        print(f"Targeted cohort stopped ({type(exc).__name__}).", file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if report["coverage_gate"]["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
