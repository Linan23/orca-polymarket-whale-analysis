"""Freeze and refresh a bounded prospective public price cohort."""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import csv
import fcntl
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile

RUN = Path(__file__).resolve().parent
sys.path.insert(0, str(RUN.parents[3]))
from analysis import audit_calendar_trader_linkage as prior
from analysis import backfill_verified_token_targets as feed
from analysis import collect_calendar_recovery as recovery
from analysis import profile_calendar_evaluation_cohort as calendar
from analysis import profile_verified_token_cohort as tokens
from analysis import collect_targeted_calendar_cohort as targeted

SPLITS = ("validation", "holdout")


def digest(data):
    return hashlib.sha256(data).hexdigest()


def utc_now():
    return datetime.now(timezone.utc)


def save_once(path, data):
    with tempfile.NamedTemporaryFile(dir=RUN) as pending:
        pending.write(data)
        pending.flush()
        os.fsync(pending.fileno())
        os.link(pending.name, path)


def freeze(client, protocol, protocol_hash):
    stages, excluded_conditions, prior_hashes = prior.verify_cohort_stages(prior.DEFAULT_STAGES)
    excluded_events = set()
    for path, stage in zip(prior.DEFAULT_STAGES, stages, strict=True):
        for period in stage["partitions"]:
            with (path / f"{period}_tokens.csv").open(encoding="utf-8", newline="") as rows:
                excluded_events.update(row["event_id"] for row in csv.DictReader(rows))
    historical = RUN.parent / "run-dt93otsz"
    historic_bytes = (historical / "manifest.json").read_bytes()
    historic = json.loads(historic_bytes)
    for split, partition in historic["partitions"].items():
        path = historical / f"{split}.csv"
        if digest(path.read_bytes()) != partition["sha256"]:
            raise ValueError("Historical groups failed checksum validation.")
        with path.open(encoding="utf-8", newline="") as rows:
            excluded_conditions.update(row["condition_ref"] for row in csv.DictReader(rows))

    tag_ids = targeted.resolve_tag_ids(client, tuple(protocol["enrollment_tag_slugs"]))
    enrolled = {}
    selection = {}
    for split in SPLITS:
        start, end = (datetime.fromisoformat(protocol[split][field]) for field in ("start_utc", "end_exclusive_utc"))
        if utc_now() >= start:
            raise ValueError("The cohort must freeze before the first prediction cutoff.")
        rows, page_limited = [], 0
        for lower, upper in protocol["catalog_days_after_split"]:
            values, capped = targeted.targeted_catalog(client, end, tag_ids, protocol["catalog_page_cap"],
                                                       min_end_days=lower, max_end_days=upper)
            rows.extend(values)
            page_limited += capped

        def assigned_here(row):
            events = row.get("events")
            if not isinstance(events, list) or len(events) != 1 or not isinstance(events[0], dict):
                return False
            event = str(events[0].get("id") or "")
            return event.isascii() and event.isdecimal() and SPLITS[int(digest(("prospective-v2/event/" + event).encode())[0], 16) % 2] == split

        open_rows = [row for row in rows if row.get("closed") is False and row.get("active") is True
                     and row.get("acceptingOrders") is True and assigned_here(row)
                     and tokens.normalized_condition(row.get("conditionId")) not in excluded_conditions
                     and all(str(event.get("id")) not in excluded_events for event in (row.get("events") or [])
                             if isinstance(event, dict))]
        picked = calendar.select_markets(open_rows, start, end, protocol["market_cap_per_split"], scoped=True)
        official = tokens.official_token_rows(client, [token for m in picked for token in m["tokens"]])
        counts = Counter()
        for market in picked:
            pairs = {}
            condition = market["condition_id"]
            for index, (token, outcome) in enumerate(market["tokens"].items()):
                official_rows = official.get(token, [])
                status, canonical = tokens.verify_token(
                    {"token_id": token, "condition_ref": condition, "outcome": outcome, "outcome_index": index},
                    official_rows,
                )
                if status == "verified" and canonical == condition:
                    pairs[token] = {field: official_rows[0].get(field) for field in (
                        "condition_id", "structural_condition_id", "outcome_index", "outcome",
                    )}
            if len(pairs) != 2:
                continue
            enrolled[condition] = {"split": split, "event": market["event_id"],
                                   "provisional_category": market["provisional_category"], "tokens": pairs}
            excluded_conditions.add(condition)
            excluded_events.add(market["event_id"])
            counts[market["provisional_category"]] += 1
        selection[split] = {"catalog_rows": len(rows), "page_limited_catalog_strata": page_limited,
                            "selected_before_verification": len(picked), "verified": sum(counts.values()),
                            "provisional_category_counts": dict(counts)}
    if any(not selection[split]["verified"] for split in SPLITS):
        raise ValueError("No exact-token markets were available for one split.")
    frozen_at = utc_now()
    if frozen_at >= datetime.fromisoformat(protocol["validation"]["start_utc"]):
        raise ValueError("Enrollment finished after the validation clock started.")
    frozen = {"frozen_at_utc": frozen_at.isoformat(), "protocol_sha256": protocol_hash,
              "capture_code_sha256": digest(Path(__file__).read_bytes()), "prior_cohort_hashes": prior_hashes,
              "historical_manifest_sha256": digest(historic_bytes), "selection": selection, "markets": enrolled}
    save_once(RUN / "enrollment.json", (json.dumps(frozen, indent=2, sort_keys=True) + "\n").encode())
    return frozen


def capture(client, protocol, frozen):
    started = utc_now()
    params = protocol["capture"]
    earliest = int((started - timedelta(minutes=params["lookback_minutes"])).timestamp())
    conditions = sorted(frozen["markets"])
    batch_size = params["batch_conditions"]
    batches = [conditions[i:i+batch_size] for i in range(0, len(conditions), batch_size)]
    db_path = RUN / "prices.sqlite"
    if not db_path.exists():
        os.close(os.open(db_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    if db_path.is_symlink() or db_path.stat().st_mode & 0o077:
        raise ValueError("Price ledger must be owner-only.")

    def scan(batch):
        try:
            expected = {t:m for condition in batch for t,m in frozen["markets"][condition]["tokens"].items()}
            raw, complete, oldest = feed.fetch_condition_batch(client, batch, earliest, params["max_pages"])
            observed = utc_now()
            rows = set()
            rejected = 0
            for item in raw:
                try:
                    price = feed.normalize_trade(item, expected)
                except ValueError:
                    rejected += 1
                    continue
                if price is not None:
                    token, epoch, value, tx = price
                    if epoch > observed.timestamp():
                        rejected += 1
                        continue
                    rows.add((token, epoch, tx, str(value.normalize()), observed.isoformat()))
            return rows, complete, len(raw), rejected
        except (ValueError, recovery.httpx.HTTPError):
            return None, False, 0, 0

    audit = Counter({"batches": len(batches), "new_prices": 0, "failed_batches": 0, "page_limited_batches": 0,
                     "complete_lookback_batches": 0, "raw_rows": 0, "rejected_rows": 0})
    with closing(sqlite3.connect(db_path)) as conn, ThreadPoolExecutor(max_workers=3) as pool:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS prices (
              token_id TEXT NOT NULL, effective_epoch INTEGER NOT NULL, tx_hash TEXT NOT NULL,
              price TEXT NOT NULL, first_seen_utc TEXT NOT NULL,
              PRIMARY KEY(token_id,effective_epoch,tx_hash,price));
            CREATE TABLE IF NOT EXISTS captures (started_utc TEXT PRIMARY KEY, summary_json TEXT NOT NULL);
        """)
        for rows, complete, raw_count, rejected in pool.map(scan, batches):
            if rows is None:
                audit["failed_batches"] += 1
                continue
            audit["complete_lookback_batches" if complete else "page_limited_batches"] += 1
            audit["raw_rows"] += raw_count
            audit["rejected_rows"] += rejected
            with conn:
                before = conn.total_changes
                conn.executemany("INSERT OR IGNORE INTO prices VALUES (?,?,?,?,?)", rows)
                audit["new_prices"] += conn.total_changes - before
        with conn:
            audit["recorded_prices_total"] = conn.execute("SELECT COUNT(*) FROM prices").fetchone()[0]
            audit["recorded_tokens_total"] = conn.execute("SELECT COUNT(DISTINCT token_id) FROM prices").fetchone()[0]
            conn.execute("INSERT INTO captures VALUES (?,?)", (started.isoformat(), json.dumps(audit, sort_keys=True)))
    return dict(audit)


parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--enroll", action="store_true")
args = parser.parse_args()
payload = (RUN / "protocol.json").read_bytes()
protocol = json.loads(payload)
with (RUN / ".capture.lock").open("a") as lock, recovery.RecoveryClient(timeout=20) as client:
    fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    path = RUN / "enrollment.json"
    frozen = freeze(client, protocol, digest(payload)) if args.enroll and not path.exists() else json.loads(path.read_bytes())
    if frozen["protocol_sha256"] != digest(payload):
        raise SystemExit("Protocol checksum mismatch.")
    print(json.dumps({"selection": frozen["selection"], "capture": capture(client, protocol, frozen),
                      "enrollment_sha256": digest(path.read_bytes())}, sort_keys=True))
