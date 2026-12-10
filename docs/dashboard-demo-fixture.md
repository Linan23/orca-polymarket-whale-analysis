# Dashboard demo fixture

The local dashboard replay uses one fictional market and one fictional trade. The archived example was open at the fixture timestamp, November 1, 2026 at 12:00 UTC. It shows a synthetic 68% YES quote and its 32% NO complement.

Run the seed from the repository root after applying the migrations to a disposable PostgreSQL database named `orca_demo`. Use the same explicitly configured `DATABASE_URL` for the migrations, seed, and demo API.

```sh
python -m alembic upgrade heads
PYTHONPATH=. python scripts/seed_dashboard_demo.py
```

The seed is transactional and safe to rerun. Use **Leaderboard → Markets → [Demo] Will Harbor City launch an electric ferry this year?**, or open `/markets/orca-demo-harbor-shuttle`. The 12-hour and 24-hour no-change baselines carry the observed quote forward. The fixture includes no saved model prediction, observed target, scored whale, or research evidence.
