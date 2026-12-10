"""Create the synthetic market used in Orca's local dashboard walkthrough."""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import select, text
from sqlalchemy.engine import make_url

from data_platform.db.session import session_scope
from data_platform.models.entities import (
    Dashboard,
    DashboardMarket,
    MarketContract,
    MarketEvent,
    MarketProfile,
    Platform,
    TransactionFact,
    UserAccount,
)


DEMO_DATABASE = "orca_demo"
MARKET_SLUG = "orca-demo-harbor-shuttle"
QUESTION = "[Demo] Will Harbor City launch an electric ferry this year?"
SOURCE = "orca_synthetic_demo_v1"
OBSERVED_AT = datetime(2026, 11, 1, 12, tzinfo=timezone.utc)
STARTS_AT = OBSERVED_AT - timedelta(days=7)
ENDS_AT = OBSERVED_AT + timedelta(days=30)
YES_QUOTE = Decimal("0.68")
NO_QUOTE = Decimal("0.32")
SHARES = Decimal("20.00")
VOLUME = SHARES * YES_QUOTE


def seed_demo(database_url: str) -> bool:
    """Insert one archived example atomically. Return false if already seeded."""
    with session_scope(database_url) as session:
        # Serialize repeated launches of this seed before reading its marker.
        session.execute(text("SELECT pg_advisory_xact_lock(91261724)"))
        existing_dashboard = session.scalar(select(Dashboard.dashboard_id).where(Dashboard.scope_label == SOURCE))
        if existing_dashboard is not None:
            return False
        if session.scalar(select(MarketContract.market_contract_id).limit(1)) is not None:
            raise SystemExit("Use a fresh orca_demo database. Market data already exists.")

        platform = session.scalar(select(Platform).where(Platform.platform_name == "polymarket"))
        if platform is None:
            platform = Platform(platform_name="polymarket", created_at=OBSERVED_AT)
            session.add(platform)
            session.flush()

        event = MarketEvent(
            platform_id=platform.platform_id,
            external_event_ref=MARKET_SLUG,
            slug=MARKET_SLUG,
            title=QUESTION,
            description="Fictional market and trade for demonstrating dashboard navigation.",
            category="technology",
            start_time=STARTS_AT,
            end_time=ENDS_AT,
            status="active",
            is_active=True,
            volume=VOLUME,
            first_seen_at=STARTS_AT,
            last_seen_at=OBSERVED_AT,
            created_at=STARTS_AT,
            updated_at=OBSERVED_AT,
        )
        account = UserAccount(
            platform_id=platform.platform_id,
            external_user_ref="orca-demo-fictitious-trader",
            display_label="Synthetic demo trader",
            first_seen_at=OBSERVED_AT,
            last_seen_at=OBSERVED_AT,
            created_at=OBSERVED_AT,
            updated_at=OBSERVED_AT,
        )
        dashboard = Dashboard(
            dashboard_date=OBSERVED_AT.date(),
            generated_at=OBSERVED_AT,
            timeframe="all",
            scope_label=SOURCE,
            notes="Synthetic historical example for local dashboard playback.",
            created_at=OBSERVED_AT,
        )
        session.add_all([event, account, dashboard])
        session.flush()

        contract = MarketContract(
            platform_id=platform.platform_id,
            event_id=event.event_id,
            external_market_ref=MARKET_SLUG,
            market_slug=MARKET_SLUG,
            question=QUESTION,
            outcome_a_label="Yes",
            outcome_b_label="No",
            is_active=True,
            accepting_orders=True,
            volume=VOLUME,
            last_trade_price=YES_QUOTE,
            start_time=STARTS_AT,
            end_time=ENDS_AT,
            first_seen_at=STARTS_AT,
            last_seen_at=OBSERVED_AT,
            created_at=STARTS_AT,
            updated_at=OBSERVED_AT,
        )
        session.add(contract)
        session.flush()

        session.add_all([
            DashboardMarket(
                dashboard_id=dashboard.dashboard_id,
                market_contract_id=contract.market_contract_id,
                market_slug=MARKET_SLUG,
                price=YES_QUOTE,
                volume=VOLUME,
                odds=YES_QUOTE,
                read_time=OBSERVED_AT,
            ),
            MarketProfile(
                dashboard_id=dashboard.dashboard_id,
                market_contract_id=contract.market_contract_id,
                market_ref=MARKET_SLUG,
                realtime_source=SOURCE,
                snapshot_time=OBSERVED_AT,
                realtime_payload={
                    "question": QUESTION,
                    "last_trade_price": float(YES_QUOTE),
                    "volume": float(VOLUME),
                    "is_active": True,
                    "is_closed": False,
                    "updated_at": OBSERVED_AT.isoformat(),
                    "outcome_probabilities": {"Yes": float(YES_QUOTE), "No": float(NO_QUOTE)},
                    "provenance": "synthetic local dashboard demo",
                },
                created_at=OBSERVED_AT,
            ),
            TransactionFact(
                user_id=account.user_id,
                market_contract_id=contract.market_contract_id,
                event_id=event.event_id,
                platform_id=platform.platform_id,
                source_transaction_id="orca-demo-fictitious-trade",
                transaction_type="trade",
                side="buy",
                outcome_label="Yes",
                price=YES_QUOTE,
                shares=SHARES,
                notional_value=VOLUME,
                transaction_time=OBSERVED_AT,
                created_at=OBSERVED_AT,
            ),
        ])
    return True


def main() -> None:
    """Require an explicitly selected PostgreSQL demo database."""
    database_url = os.getenv("DATABASE_URL")
    if not database_url:
        raise SystemExit("Set DATABASE_URL for the dedicated PostgreSQL orca_demo database.")
    url = make_url(database_url)
    if url.get_backend_name() != "postgresql" or url.database != DEMO_DATABASE:
        raise SystemExit("The dashboard fixture can only be seeded into a PostgreSQL database named orca_demo.")
    if seed_demo(database_url):
        print(f"Seeded the synthetic dashboard market {MARKET_SLUG}.")
    else:
        print(f"Synthetic dashboard market {MARKET_SLUG} is already seeded.")


if __name__ == "__main__":
    main()
