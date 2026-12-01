"""Measure historical same-outcome trade coverage without exporting market rows."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sys

from sqlalchemy import create_engine, text
from sqlalchemy.exc import SQLAlchemyError


TRADE_INPUT = """
    SELECT m.market_contract_id AS contract_id, NULLIF(BTRIM(m.condition_ref), '') AS condition_ref,
           t.transaction_time AS observed_at,
           LOWER(BTRIM(t.outcome_label)) AS outcome, t.transaction_id AS observation_id
    FROM analytics.transaction_fact AS t
    JOIN analytics.market_contract AS m
      ON m.market_contract_id = t.market_contract_id AND m.platform_id = t.platform_id
    JOIN analytics.platform AS p ON p.platform_id = m.platform_id
    WHERE LOWER(p.platform_name) = 'polymarket'
      AND t.transaction_type = 'trade'
      AND t.price BETWEEN 0 AND 1
      AND ISFINITE(t.transaction_time)
      AND NULLIF(BTRIM(t.outcome_label), '') IS NOT NULL
      AND LOWER(BTRIM(t.outcome_label)) IN
          (LOWER(BTRIM(m.outcome_a_label)), LOWER(BTRIM(m.outcome_b_label)))
"""

# Keep all eligible trades in the horizon windows. Filter to one anchor per
# six-hour bucket only after matching, so later intra-bucket targets survive.
MATCH_CTES = """
, candidates AS (
    SELECT contract_id, condition_ref, outcome, observed_at,
           ROW_NUMBER() OVER (
               PARTITION BY contract_id, outcome,
                   DATE_BIN(INTERVAL '6 hours', observed_at, TIMESTAMPTZ '1970-01-01 00:00:00Z')
               ORDER BY observed_at, observation_id
           ) AS anchor_rank,
           MIN(observed_at) OVER (
               PARTITION BY contract_id, outcome ORDER BY observed_at
               RANGE BETWEEN INTERVAL '12 hours' FOLLOWING AND INTERVAL '13 hours' FOLLOWING
           ) AS target_12h,
           MIN(observed_at) OVER (
               PARTITION BY contract_id, outcome ORDER BY observed_at
               RANGE BETWEEN INTERVAL '24 hours' FOLLOWING AND INTERVAL '25 hours' FOLLOWING
           ) AS target_24h
    FROM observations
), anchors AS (
    SELECT contract_id, condition_ref, outcome, observed_at, target_12h, target_24h
    FROM candidates WHERE anchor_rank = 1
)
"""

COVERAGE_QUERY = text(f"""
    WITH observations AS ({TRADE_INPUT})
    {MATCH_CTES}
    SELECT COUNT(*) AS anchors,
           COUNT(DISTINCT contract_id) AS contracts,
           COUNT(DISTINCT condition_ref) AS known_conditions,
           COUNT(DISTINCT (contract_id, outcome)) AS contract_outcomes,
           MIN(observed_at) AS first_anchor_utc,
           MAX(observed_at) AS last_anchor_utc,
           COUNT(target_12h) AS matched_12h,
           COUNT(target_24h) AS matched_24h,
           COUNT(*) FILTER (WHERE target_12h IS NOT NULL AND target_24h IS NOT NULL) AS matched_both,
           COUNT(DISTINCT contract_id) FILTER (WHERE target_12h IS NOT NULL) AS contracts_matched_12h,
           COUNT(DISTINCT contract_id) FILTER (WHERE target_24h IS NOT NULL) AS contracts_matched_24h,
           COUNT(DISTINCT condition_ref) FILTER (WHERE target_12h IS NOT NULL) AS conditions_matched_12h,
           COUNT(DISTINCT condition_ref) FILTER (WHERE target_24h IS NOT NULL) AS conditions_matched_24h,
           COUNT(*) FILTER (WHERE observed_at + INTERVAL '25 hours' > (
               SELECT MAX(observed_at) FROM observations
           )) AS anchors_with_24h_window_past_last_eligible_trade
    FROM anchors
""")

RESOLUTION_QUERY = text("""
    SELECT COUNT(*) AS stored_polymarket_resolution_rows,
           COUNT(*) FILTER (WHERE r.resolver_method IN (
               'trade_price_extreme_fallback', 'last_trade_price_threshold'
           )) AS known_price_heuristic_rows
    FROM analytics.resolved_condition AS r
    JOIN analytics.platform AS p ON p.platform_id = r.platform_id
    WHERE LOWER(p.platform_name) = 'polymarket'
""")


def profile(database_url: str) -> dict:
    """Read the two aggregate diagnostics from a single database snapshot."""
    engine = create_engine(database_url)
    try:
        with engine.connect().execution_options(isolation_level="REPEATABLE READ") as conn:
            with conn.begin():
                conn.execute(text("SET TRANSACTION READ ONLY"))
                conn.execute(text("SET LOCAL TIME ZONE 'UTC'"))
                coverage = dict(conn.execute(COVERAGE_QUERY).mappings().one())
                resolutions = dict(conn.execute(RESOLUTION_QUERY).mappings().one())
    finally:
        engine.dispose()
    for horizon in (12, 24):
        count = coverage[f"matched_{horizon}h"]
        coverage[f"missing_{horizon}h"] = coverage["anchors"] - count
        coverage[f"matched_fraction_{horizon}h"] = count / coverage["anchors"] if coverage["anchors"] else None
    return {
        "schema_version": 1,
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "profiler_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "scope": "unreviewed_historical_polymarket_trade_coverage",
        "anchor_policy": "first eligible trade per contract/outcome per fixed six-hour UTC bucket",
        "attempted_source": "same_contract_same_outcome_trade",
        "missing_reason": "no eligible exact-side trade in inclusive forward window",
        "forward_tolerance_minutes": 60,
        "orderbook_policy": "excluded pending historical market and outcome-token provenance checks",
        "coverage": coverage,
        "resolution_inventory": resolutions,
        "authoritative_resolution_verification_performed": False,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database-url", default=os.getenv("DATABASE_URL"))
    args = parser.parse_args()
    if not args.database_url:
        parser.error("Set DATABASE_URL or supply --database-url.")
    try:
        report = profile(args.database_url)
    except (SQLAlchemyError, ValueError):
        print("Historical coverage audit failed during database access.", file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2, sort_keys=True, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
