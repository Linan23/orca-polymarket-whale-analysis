"""Check the database-backed professor demo over its public local HTTP port."""

from argparse import ArgumentParser
import json
from urllib.request import urlopen


def check(base_url: str) -> None:
    def request(path):
        with urlopen(f"{base_url.rstrip('/')}{path}", timeout=10) as response:
            return response.read()

    def payload(path):
        return json.loads(request(path))

    slug = "orca-demo-harbor-shuttle"
    for route in ("/", "/leaderboard", f"/markets/{slug}"):
        assert b'<div id="root"></div>' in request(route), route
    assert payload("/health") == {"status": "ok", "database": "ok"}
    home = payload("/api/dashboard/home")["summary"]
    assert home["platform_coverage"][0]["transaction_count"] == 1
    markets = payload("/api/dashboards/latest/markets")["markets"]["items"]
    assert len(markets) == 1 and markets[0]["market_slug"] == slug
    profile = payload(f"/api/markets/{slug}/profile/full")
    assert profile["profile"]["realtime_source"] == "orca_synthetic_demo_v1"
    trend = profile["ml_prediction_trend"]
    assert trend["model_prediction_available"] is False
    for horizon in ("12h", "24h"):
        rows = {item["side_label"]: item for item in trend["windows"][horizon]}
        assert rows.keys() == {"Yes", "No"}
        for outcome, quote in (("Yes", 68), ("No", 32)):
            row = rows[outcome]
            assert row["current_odds_pct"] == row["predicted_future_odds_pct"] == quote
            assert row["predicted_delta_pts"] == 0
            assert row["prediction_source"] == "current_odds_baseline"
    print("Verified PostgreSQL, Homepage, Leaderboard, Market Profile, and both forecast horizons.")


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("url", nargs="?", default="http://localhost:8080")
    check(parser.parse_args().url)
