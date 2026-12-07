# Reproduce the Orca demo

Use Node.js 22.12 or later and npm. The first run needs an internet connection to download the locked frontend dependencies.

From the repository root, run:

```sh
node demo/run.mjs
```

The command prints the manifest directory and opens Research Coverage at [http://127.0.0.1:5173/research-coverage](http://127.0.0.1:5173/research-coverage). This walkthrough runs in the browser with synthetic data and requires no PostgreSQL, API credentials, or private artifacts.

1. Click **Load coverage manifest** and choose `data_platform/runtime/public-demo/synthetic-coverage-below-floor.json`. The 12-hour horizon has 28 labeled markets and clears the 20-market minimum. The 24-hour horizon has 17 and falls short.
2. Load `synthetic-coverage-floor-met.json` from the same directory. The 24-hour count is now 23, and both horizons pass. The page shows **Model evaluation is pending**.
3. In a second terminal at the repository root, run the no-change example:

   ```sh
   node demo/run.mjs --baseline 40 48
   ```

   The inputs are the starting and observed prices in percent. The benchmark predicts 40%, and the command reports an absolute error of 8.0 percentage points. Try changing either input to reproduce a different error.

Stop the dashboard with `Ctrl+C`. If port 5173 is in use, set `ORCA_DEMO_PORT` to a free port before running the command. Use the URL printed in the terminal if the browser does not open automatically.

## Research scope

The synthetic manifests demonstrate data coverage. The example executes the fixed no-change rule for one synthetic observation. The project has yet to establish whether whale activity improves forecasts. For the full application with a database, follow [local setup](../docs/SETUP_LOCAL.md). For repository-level checks, run `bash scripts/verify_repository.sh`.
