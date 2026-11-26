"""Check Polymarket outcome-token identity and report historical trade coverage."""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sys

import httpx
from sqlalchemy import create_engine, text
from sqlalchemy.exc import SQLAlchemyError

if __package__:
    from .profile_price_horizon_coverage import MATCH_CTES, TRADE_INPUT
else:
    from profile_price_horizon_coverage import MATCH_CTES, TRADE_INPUT


TOKEN_ENDPOINT = "https://data-api.polymarket.com/v2/tokens"
MAX_UINT256 = (1 << 256) - 1
CONDITION_ID = re.compile(r"0x[0-9a-f]{64}")
COUNT_FIELDS = ("anchors", "matched_12h", "matched_24h", "matched_both")

COHORT_QUERY = text(f"""
    WITH observations AS ({TRADE_INPUT})
    {MATCH_CTES}
    SELECT m.external_market_ref AS token_id, a.condition_ref, a.outcome,
           COUNT(*) AS anchors,
           COUNT(a.target_12h) AS matched_12h,
           COUNT(a.target_24h) AS matched_24h,
           COUNT(*) FILTER (WHERE a.target_12h IS NOT NULL AND a.target_24h IS NOT NULL) AS matched_both
    FROM anchors AS a
    JOIN analytics.market_contract AS m ON m.market_contract_id = a.contract_id
    GROUP BY m.external_market_ref, a.condition_ref, a.outcome
    ORDER BY m.external_market_ref, a.condition_ref, a.outcome
""")


def valid_token_id(value: object) -> bool:
    return (
        isinstance(value, str)
        and re.fullmatch(r"[1-9][0-9]{0,77}", value) is not None
        and int(value) <= MAX_UINT256
    )


def normalized_condition(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    condition = value.strip().lower()
    return condition if CONDITION_ID.fullmatch(condition) else None


def normalized_outcome(value: object) -> str:
    return value.strip().lower() if isinstance(value, str) else ""


def official_token_rows(client: httpx.Client, token_ids: list[str]) -> dict[str, list[dict]]:
    """Request at most 50 public token IDs at once and preserve duplicate rows."""
    if not all(valid_token_id(token) for token in token_ids):
        raise ValueError("Invalid lookup token.")
    token_ids = sorted(set(token_ids))
    found = defaultdict(list)
    for offset in range(0, len(token_ids), 50):
        batch = token_ids[offset : offset + 50]
        requested = set(batch)
        response = client.get(TOKEN_ENDPOINT, params={"token_id": ",".join(batch)})
        response.raise_for_status()
        envelope = response.json()
        rows = envelope.get("data") if isinstance(envelope, dict) else None
        if not isinstance(rows, list):
            raise ValueError("Invalid token response envelope.")
        for row in rows:
            if not isinstance(row, dict) or not valid_token_id(row.get("token_id")):
                raise ValueError("Invalid token response row.")
            if row["token_id"] not in requested:
                raise ValueError("Unexpected token response row.")
            found[row["token_id"]].append(row)
    return dict(found)


def verify_token(local: dict, official_rows: list[dict]) -> tuple[str, str | None]:
    """Verify token identity, condition, outcome label and available slot evidence."""
    token_id = local.get("token_id")
    condition = normalized_condition(local.get("condition_ref"))
    if not valid_token_id(token_id):
        return "invalid_local_token", None
    if condition is None:
        return "invalid_local_condition", None
    if not official_rows:
        return "lookup_miss", None
    if len(official_rows) != 1:
        return "ambiguous_official_token", None
    official = official_rows[0]
    if official.get("token_id") != token_id:
        return "token_mismatch", None
    canonical = normalized_condition(official.get("condition_id"))
    structural = normalized_condition(official.get("structural_condition_id"))
    if canonical is None or condition not in {canonical, structural}:
        return "condition_mismatch", None
    outcome = normalized_outcome(local.get("outcome"))
    if not outcome or outcome != normalized_outcome(official.get("outcome")):
        return "outcome_mismatch", None
    slot = official.get("outcome_index")
    local_slot = local.get("outcome_index")
    if type(slot) is not int or slot not in (0, 1):
        return "invalid_official_slot", None
    if local_slot is not None and (type(local_slot) is not int or local_slot != slot):
        return "slot_mismatch", None
    return "verified", canonical


def summarize(rows: list[dict], official: dict[str, list[dict]]) -> dict:
    verification = Counter()
    coverage = dict.fromkeys(COUNT_FIELDS, 0)
    verified_tokens = set()
    conditions = set()
    matched_conditions = {field: set() for field in COUNT_FIELDS[1:]}
    for row in rows:
        status, canonical = verify_token(row, official.get(row["token_id"], []))
        verification[status] += 1
        if canonical is None:
            continue
        verified_tokens.add(row["token_id"])
        conditions.add(canonical)
        for field in COUNT_FIELDS:
            coverage[field] += row[field]
        for field, matching_conditions in matched_conditions.items():
            if row[field] > 0:
                matching_conditions.add(canonical)
    for field, matching_conditions in matched_conditions.items():
        coverage[f"conditions_{field}"] = len(matching_conditions)
        coverage[f"fraction_{field}"] = coverage[field] / coverage["anchors"] if coverage["anchors"] else None
    return {
        "local_trade_groups": len(rows),
        "verification_counts": dict(verification),
        "verified_coverage": {
            "tokens": len(verified_tokens),
            "conditions": len(conditions),
            **coverage,
        },
    }


def profile(database_url: str) -> dict:
    engine = create_engine(database_url)
    try:
        with engine.connect().execution_options(isolation_level="REPEATABLE READ") as conn:
            with conn.begin():
                conn.execute(text("SET TRANSACTION READ ONLY"))
                conn.execute(text("SET LOCAL TIME ZONE 'UTC'"))
                rows = [dict(row) for row in conn.execute(COHORT_QUERY).mappings()]
    finally:
        engine.dispose()
    token_ids = [
        row["token_id"] for row in rows
        if valid_token_id(row["token_id"]) and normalized_condition(row["condition_ref"])
    ]
    with httpx.Client(timeout=20) as client:
        official = official_token_rows(client, token_ids)
    return {
        "schema_version": 1,
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "profiler_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "alignment_source_sha256": hashlib.sha256((TRADE_INPUT + MATCH_CTES).encode()).hexdigest(),
        "scope": "historical eligibility of official outcome tokens with local trade history",
        "anchor_policy": "first eligible trade per token and outcome in each six-hour UTC bucket",
        "forward_tolerance_minutes": 60,
        "requested_distinct_tokens": len(set(token_ids)),
        **summarize(rows, official),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database-url", default=os.getenv("DATABASE_URL"))
    args = parser.parse_args()
    if not args.database_url:
        parser.error("Set DATABASE_URL or supply --database-url.")
    try:
        report = profile(args.database_url)
    except httpx.HTTPStatusError as exc:
        print(f"Token cohort audit stopped with HTTP status {exc.response.status_code}.", file=sys.stderr)
        return 2
    except (SQLAlchemyError, httpx.RequestError, ValueError) as exc:
        print(f"Token cohort audit stopped ({type(exc).__name__}).", file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
