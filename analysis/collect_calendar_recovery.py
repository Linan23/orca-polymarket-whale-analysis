"""Collect fresh evaluation dates for the remaining category coverage gaps."""

from __future__ import annotations

import argparse
import csv
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import time

import httpx

if __package__:
    from . import collect_targeted_calendar_cohort as targeted
    from . import profile_calendar_evaluation_cohort as calendar
else:
    import collect_targeted_calendar_cohort as targeted
    import profile_calendar_evaluation_cohort as calendar


RECOVERY_PERIODS = (
    ("validation", "2026-08-24", "2026-08-31"),
    ("validation", "2026-09-14", "2026-09-21"),
    ("holdout", "2026-10-19", "2026-10-26"),
    ("holdout", "2026-11-16", "2026-11-19"),
)
RECOVERY_TAGS = {
    **targeted.TAG_SLUGS,
    "crypto": ("crypto", "bitcoin", "ethereum", "solana", "xrp", "altcoins", "crypto-prices"),
}
RETRYABLE_STATUSES = {429, 500, 502, 503, 504}


class RecoveryClient(httpx.Client):
    """Retry transient public API responses without logging request parameters."""

    def get(self, url, **kwargs):
        for delay in (0, 0.5, 1.5):
            if delay:
                time.sleep(delay)
            response = super().get(url, **kwargs)
            if response.status_code not in RETRYABLE_STATUSES:
                break
        return response


def recovery_weeks() -> list[tuple[str, str, datetime, datetime]]:
    return [
        (f"{split}-{first}", split, calendar.utc_date(first), calendar.utc_date(last))
        for split, first, last in RECOVERY_PERIODS
    ]


def validate_schedule(original: list[tuple], new: list[tuple], as_of: datetime) -> None:
    """Guard against reused cutoff dates and incomplete forward follow-up."""
    combined = original + new
    if len({name for name, _, _, _ in combined}) != len(combined):
        raise ValueError("Evaluation week identifiers are repeated.")
    ordered = sorted(combined, key=lambda week: week[2])
    if any(start >= end for _, _, start, end in ordered):
        raise ValueError("Evaluation cutoff intervals must have positive duration.")
    if any(first[3] > second[2] for first, second in zip(ordered, ordered[1:])):
        raise ValueError("Evaluation cutoff intervals overlap.")
    if max(end for _, split, _, end in combined if split == "validation") + timedelta(hours=25) >= min(
        start for _, split, start, _ in combined if split == "holdout"
    ):
        raise ValueError("Validation follow-up crosses the holdout.")
    if max(end for _, _, _, end in new) + timedelta(hours=25) > as_of:
        raise ValueError("The latest recovery period still needs follow-up.")


def load_supplement(
    path: Path, baseline: dict, baseline_hash: str, events: set[str], conditions: set[str],
) -> tuple[dict, set[str], set[str], str]:
    directory = path.resolve()
    if not directory.is_relative_to(calendar.OUTPUT_ROOT.resolve()):
        raise ValueError("Use a local targeted-cohort run.")
    raw = (directory / "manifest.json").read_bytes()
    report = json.loads(raw)
    if report.get("baseline_manifest_sha256") != baseline_hash:
        raise ValueError("The supplement references a different baseline.")
    original = baseline["partitions"]
    weeks = report["partitions"]
    if set(weeks) != set(original):
        raise ValueError("The supplement does not cover the original six-week schedule.")
    all_events, all_conditions = set(events), set(conditions)
    for name, summary in weeks.items():
        for field in ("split", "cutoff_start_utc", "cutoff_end_exclusive_utc"):
            if summary[field] != original[name][field]:
                raise ValueError("The supplement altered the original split boundaries.")
        for suffix, key in (("tokens", "token_mapping_sha256"), ("trades", "trade_sha256")):
            artifact = directory / f"{name}_{suffix}.csv"
            if hashlib.sha256(artifact.read_bytes()).hexdigest() != summary[key]:
                raise ValueError("A supplemental artifact does not match its checksum.")
        with (directory / f"{name}_tokens.csv").open(newline="", encoding="utf-8") as handle:
            members = list(csv.DictReader(handle))
        links = {(row["event_id"], row["condition_id"]) for row in members}
        week_events = {event for event, _ in links}
        week_conditions = {condition for _, condition in links}
        if len(links) != len(week_events) or len(links) != len(week_conditions) or len(links) != summary["verified_conditions"]:
            raise ValueError("Supplemental condition and event membership does not reconcile.")
        if week_events & all_events or week_conditions & all_conditions:
            raise ValueError("The supplement overlaps prior enrollment.")
        all_events.update(week_events)
        all_conditions.update(week_conditions)
    expected_gate = targeted.combine_support(original, weeks)
    if expected_gate != report["coverage_gate"]:
        raise ValueError("The supplement coverage summary does not reconcile.")
    return report, all_events, all_conditions, hashlib.sha256(raw).hexdigest()


def select_long_lived(rows: list[dict], start: datetime, end: datetime, cap: int, category: str) -> list[dict]:
    if category == "crypto":
        durable = []
        for row in rows:
            listed, closes = calendar.iso_time(row.get("startDate")), calendar.iso_time(row.get("endDate"))
            if listed is not None and closes is not None and closes - listed >= timedelta(days=14):
                durable.append(row)
        rows = durable
    return calendar.select_markets(rows, start, end, cap, scoped=True, categories=(category,))


def recovery_catalog(client, end, tags, page_cap=3):
    rows, capped = [], 0
    for lower, upper in ((2, 30), (30, 60), (60, 90)):
        page, truncated = targeted.targeted_catalog(
            client, end, tags, page_cap=page_cap, min_end_days=lower, max_end_days=upper,
        )
        rows.extend(page)
        capped += truncated
    return rows, capped


def run(baseline_path: Path, supplement_path: Path, cap: int, pages: int, catalog_pages: int = 3) -> dict:
    baseline, events, conditions, baseline_hash = targeted.load_baseline(baseline_path)
    prior, events, conditions, supplement_hash = load_supplement(
        supplement_path, baseline, baseline_hash, events, conditions,
    )
    new = recovery_weeks()
    validate_schedule(calendar.evaluation_weeks(True), new, datetime.now(timezone.utc))
    deficient = {
        split: set() for split in ("validation", "holdout")
    }
    for stratum in prior["coverage_gate"]["deficient_strata"]:
        deficient[stratum["split"]].add(stratum["category"])
    summaries, outputs = {}, {}
    with RecoveryClient(timeout=25) as client:
        categories = deficient["validation"] | deficient["holdout"]
        tag_ids = {name: targeted.resolve_tag_ids(client, slugs) for name, slugs in RECOVERY_TAGS.items()
                   if name in categories}
        for week, split, start, end in new:
            selected = []
            catalog_audit = {}
            for category, tags in tag_ids.items():
                if category not in deficient[split]:
                    continue
                rows, capped = recovery_catalog(client, end, tags, catalog_pages)
                remaining = targeted.remaining_markets(rows, events, conditions)
                picked = select_long_lived(remaining, start, end, cap, category)
                selected.extend(picked)
                events.update(row["event_id"] for row in picked)
                conditions.update(row["condition_id"] for row in picked)
                catalog_audit[category] = {"catalog_rows": len(rows), "capped_tag_strata": capped,
                                           "selected_conditions": len(picked)}
            trades, membership, summary = calendar.collect_period(client, selected, start, end, pages)
            outputs[week] = trades, membership
            summaries[week] = {
                **summary, "split": split, "cutoff_start_utc": start.isoformat(),
                "cutoff_end_exclusive_utc": end.isoformat(), "targeted_catalog": catalog_audit,
            }

    directory = Path(tempfile.mkdtemp(prefix="recovery-", dir=calendar.OUTPUT_ROOT))
    for week, (trades, members) in outputs.items():
        for suffix, column, fields, records in (
            ("trades", "trade_sha256", targeted.TRADE_FIELDS, trades),
            ("tokens", "token_mapping_sha256", targeted.TOKEN_FIELDS, members),
        ):
            summaries[week][column] = targeted.write_csv(directory / f"{week}_{suffix}.csv", fields, records)
    combined = {
        (stage, week): summary
        for stage, weeks in (
            ("baseline", baseline["partitions"]), ("targeted", prior["partitions"]), ("recovery", summaries),
        )
        for week, summary in weeks.items()
    }
    report = {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "collector_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "baseline_manifest_sha256": baseline_hash,
        "targeted_manifest_sha256": supplement_hash,
        "prior_coverage_gate": prior["coverage_gate"],
        "coverage_gate": calendar.summarize_support(combined),
        "partitions": summaries,
        "crypto_minimum_scheduled_lifetime_days": 14,
        "official_catalog_tags": tag_ids,
        "conditions_per_category_week_cap": cap,
        "max_pages_per_trade_batch": pages,
        "max_catalog_pages_per_tag_band_state": catalog_pages,
        "training_approved": False,
    }
    manifest = directory / "manifest.json"
    manifest.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    manifest.chmod(0o600)
    return {**report, "output_directory": str(directory)}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("baseline", type=Path)
    parser.add_argument("supplement", type=Path)
    parser.add_argument("--conditions-per-category-week", type=int, choices=range(1, 81), default=40)
    parser.add_argument("--max-pages-per-batch", type=int, choices=range(1, 41), default=20)
    parser.add_argument("--catalog-pages-per-tag-band", type=int, choices=range(1, 11), default=3)
    args = parser.parse_args()
    try:
        report = run(args.baseline, args.supplement, args.conditions_per_category_week,
                     args.max_pages_per_batch, args.catalog_pages_per_tag_band)
    except httpx.HTTPStatusError as exc:
        url = exc.request.url
        print(f"Recovery stopped with HTTP status {exc.response.status_code} from {url.host}{url.path}.",
              file=sys.stderr)
        return 2
    except (httpx.RequestError, ValueError, OSError, KeyError, TypeError) as exc:
        print(f"Recovery stopped ({type(exc).__name__}).", file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if report["coverage_gate"]["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
