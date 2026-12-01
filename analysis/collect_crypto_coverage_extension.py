"""Add disjoint crypto-only calendar windows to the existing coverage pilot."""

from __future__ import annotations

import argparse
import csv
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import sys
import tempfile

import httpx

if __package__:
    from . import collect_calendar_recovery as recovery
    from . import collect_targeted_calendar_cohort as targeted
    from . import profile_calendar_evaluation_cohort as calendar
else:
    import collect_calendar_recovery as recovery
    import collect_targeted_calendar_cohort as targeted
    import profile_calendar_evaluation_cohort as calendar


def extension_weeks(as_of: datetime, include_october_window: bool,
                    include_july_window: bool = False) -> list[tuple[str, str, datetime, datetime]]:
    if as_of.tzinfo is None:
        raise ValueError("The coverage watermark must include a timezone.")
    start = calendar.utc_date("2026-11-19")
    full_end = calendar.utc_date("2026-11-22")
    end = full_end if full_end + timedelta(hours=25) <= as_of else calendar.utc_date("2026-11-21")
    weeks = [
        ("validation-2026-08-31", "validation", calendar.utc_date("2026-08-31"), calendar.utc_date("2026-09-07")),
        ("holdout-2026-11-19", "holdout", start, end),
    ]
    if include_october_window:
        weeks.insert(1, ("holdout-2026-10-07", "holdout", calendar.utc_date("2026-10-07"),
                         calendar.utc_date("2026-10-12")))
    if include_july_window:
        weeks.append(("validation-2026-07-06", "validation", calendar.utc_date("2026-07-06"),
                      calendar.utc_date("2026-07-13")))
    return weeks


def read_stage(path: Path) -> tuple[Path, dict, str]:
    directory = path.resolve()
    if not directory.is_relative_to(calendar.OUTPUT_ROOT.resolve()):
        raise ValueError("Use a local calendar-cohort run.")
    raw = (directory / "manifest.json").read_bytes()
    return directory, json.loads(raw), hashlib.sha256(raw).hexdigest()


def checked_membership(directory: Path, report: dict, expected: list[tuple], events: set[str],
                       conditions: set[str]) -> tuple[set[str], set[str]]:
    weeks = report["partitions"]
    if set(weeks) != {week for week, _, _, _ in expected}:
        raise ValueError("A prior run did not retain its fixed schedule.")
    events, conditions = set(events), set(conditions)
    for week, split, start, end in expected:
        summary = weeks[week]
        if (summary["split"], summary["cutoff_start_utc"], summary["cutoff_end_exclusive_utc"]) != (
            split, start.isoformat(), end.isoformat(),
        ):
            raise ValueError("A prior run altered a split boundary.")
        for suffix, key in (("tokens", "token_mapping_sha256"), ("trades", "trade_sha256")):
            artifact = directory / f"{week}_{suffix}.csv"
            if hashlib.sha256(artifact.read_bytes()).hexdigest() != summary[key]:
                raise ValueError("A prior artifact does not match its checksum.")
        with (directory / f"{week}_tokens.csv").open(newline="", encoding="utf-8") as handle:
            links = {(row["event_id"], row["condition_id"]) for row in csv.DictReader(handle)}
        week_events = {event for event, _ in links}
        week_conditions = {condition for _, condition in links}
        if len(links) != len(week_events) or len(links) != len(week_conditions) or len(links) != summary["verified_conditions"]:
            raise ValueError("Prior condition and event membership does not reconcile.")
        if events & week_events or conditions & week_conditions:
            raise ValueError("A prior run overlaps prior enrollment.")
        events.update(week_events)
        conditions.update(week_conditions)
    return events, conditions


def checked_recovery(
    path: Path,
    prior_stages: tuple[dict, dict],
    prior_hashes: tuple[str, str],
    events: set[str],
    conditions: set[str],
) -> tuple[dict, set[str], set[str], str]:
    directory, report, digest = read_stage(path)
    if (report["baseline_manifest_sha256"], report["targeted_manifest_sha256"]) != prior_hashes:
        raise ValueError("The recovery run references different prior manifests.")
    events, conditions = checked_membership(directory, report, recovery.recovery_weeks(), events, conditions)
    if report["coverage_gate"] != combined_support((*prior_stages, report)):
        raise ValueError("The recovery coverage summary does not reconcile.")
    return report, events, conditions, digest


def checked_extension(path: Path, prior_stages: tuple[dict, ...], prior_hashes: tuple[str, ...],
                      events: set[str], conditions: set[str]) -> tuple[dict, list[tuple], set[str], set[str], str]:
    directory, report, digest = read_stage(path)
    keys = ("baseline_manifest_sha256", "targeted_manifest_sha256", "recovery_manifest_sha256")
    if tuple(report[key] for key in keys) != prior_hashes or report.get("prior_extension_manifest_sha256"):
        raise ValueError("Use a first-stage extension of the three canonical runs.")
    if report.get("category_scope") != "crypto":
        raise ValueError("The prior extension did not retain crypto-only enrollment.")
    expected = extension_weeks(
        datetime.fromisoformat(report["collection_start_utc"]),
        report["october_window_overlaps_noncanonical_exploratory_pilot"],
        report.get("july_validation_window", False),
    )
    events, conditions = checked_membership(directory, report, expected, events, conditions)
    if report["coverage_gate"] != combined_support((*prior_stages, report)):
        raise ValueError("The prior extension coverage does not reconcile.")
    return report, expected, events, conditions, digest


def combined_support(stages: tuple[dict, ...]) -> dict:
    weeks = {
        (stage, week): summary
        for stage, report in enumerate(stages)
        for week, summary in report["partitions"].items()
    }
    return calendar.summarize_support(weeks)


def run(baseline_path: Path, targeted_path: Path, recovery_path: Path, *,
        cap: int, trade_pages: int, catalog_pages: int, include_october_window: bool,
        include_july_window: bool = False, prior_extension_path: Path | None = None) -> dict:
    baseline, events, conditions, baseline_hash = targeted.load_baseline(baseline_path)
    prior, events, conditions, targeted_hash = recovery.load_supplement(
        targeted_path, baseline, baseline_hash, events, conditions,
    )
    recovered, events, conditions, recovery_hash = checked_recovery(
        recovery_path, (baseline, prior), (baseline_hash, targeted_hash), events, conditions,
    )
    stages = (baseline, prior, recovered)
    original = calendar.evaluation_weeks(True) + recovery.recovery_weeks()
    previous_extension_hash = None
    previous_extension_weeks = []
    if prior_extension_path is not None:
        extension, previous_extension_weeks, events, conditions, previous_extension_hash = checked_extension(
            prior_extension_path, stages, (baseline_hash, targeted_hash, recovery_hash), events, conditions,
        )
        stages += (extension,)
    as_of = datetime.now(timezone.utc)
    already_collected = {week for week, _, _, _ in previous_extension_weeks}
    weeks = [row for row in extension_weeks(as_of, include_october_window, include_july_window)
             if row[0] not in already_collected]
    if not weeks:
        raise ValueError("No fresh extension period was selected.")
    recovery.validate_schedule(original + previous_extension_weeks, weeks, as_of)
    summaries, outputs = {}, {}
    with recovery.RecoveryClient(timeout=25) as client:
        tag_ids = targeted.resolve_tag_ids(client, recovery.RECOVERY_TAGS["crypto"])
        for week, split, start, end in weeks:
            rows, capped = recovery.recovery_catalog(client, end, tag_ids, catalog_pages)
            remaining = targeted.remaining_markets(rows, events, conditions)
            selected = recovery.select_long_lived(remaining, start, end, cap, "crypto")
            events.update(row["event_id"] for row in selected)
            conditions.update(row["condition_id"] for row in selected)
            trades, membership, summary = calendar.collect_period(client, selected, start, end, trade_pages)
            outputs[week] = trades, membership
            summaries[week] = {
                **summary,
                "split": split,
                "cutoff_start_utc": start.isoformat(),
                "cutoff_end_exclusive_utc": end.isoformat(),
                "catalog_rows": len(rows),
                "unseen_catalog_rows": len(remaining),
                "capped_catalog_tag_strata": capped,
            }

    directory = Path(tempfile.mkdtemp(prefix="crypto-extension-", dir=calendar.OUTPUT_ROOT))
    for week, (trades, members) in outputs.items():
        for suffix, column, fields, records in (
            ("trades", "trade_sha256", targeted.TRADE_FIELDS, trades),
            ("tokens", "token_mapping_sha256", targeted.TOKEN_FIELDS, members),
        ):
            summaries[week][column] = targeted.write_csv(directory / f"{week}_{suffix}.csv", fields, records)
    report = {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "collection_start_utc": as_of.isoformat(),
        "collector_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "baseline_manifest_sha256": baseline_hash,
        "targeted_manifest_sha256": targeted_hash,
        "recovery_manifest_sha256": recovery_hash,
        "prior_extension_manifest_sha256": previous_extension_hash,
        "prior_coverage_gate": stages[-1]["coverage_gate"],
        "coverage_gate": combined_support((*stages, {"partitions": summaries})),
        "partitions": summaries,
        "category_scope": "crypto",
        "crypto_minimum_scheduled_lifetime_days": 14,
        "selection": "public catalog metadata only, condition and event disjoint from all canonical stages",
        "october_window_overlaps_noncanonical_exploratory_pilot": include_october_window,
        "july_validation_window": include_july_window,
        "official_catalog_tags": tag_ids,
        "conditions_per_week_cap": cap,
        "max_pages_per_trade_batch": trade_pages,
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
    parser.add_argument("targeted", type=Path)
    parser.add_argument("recovery", type=Path)
    parser.add_argument("--conditions-per-week", type=int, choices=range(1, 121), default=80, metavar="1..120")
    parser.add_argument("--max-pages-per-batch", type=int, choices=range(1, 41), default=12, metavar="1..40")
    parser.add_argument("--catalog-pages-per-tag-band", type=int, choices=range(1, 11), default=2, metavar="1..10")
    parser.add_argument("--include-october-window", action="store_true")
    parser.add_argument("--include-july-window", action="store_true")
    parser.add_argument("--prior-extension", type=Path,
                        help="Preserve the hashes, membership, and dates of a first-stage crypto extension.")
    args = parser.parse_args()
    try:
        report = run(args.baseline, args.targeted, args.recovery, cap=args.conditions_per_week,
                     trade_pages=args.max_pages_per_batch, catalog_pages=args.catalog_pages_per_tag_band,
                     include_october_window=args.include_october_window, include_july_window=args.include_july_window,
                     prior_extension_path=args.prior_extension)
    except httpx.HTTPStatusError as exc:
        url = exc.request.url
        print(f"Crypto extension stopped with HTTP status {exc.response.status_code} from {url.host}{url.path}.",
              file=sys.stderr)
        return 2
    except (httpx.RequestError, ValueError, OSError, KeyError, TypeError) as exc:
        print(f"Crypto extension stopped ({type(exc).__name__}).", file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if report["coverage_gate"]["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
