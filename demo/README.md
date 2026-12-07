# Reproduce the Orca demo

Use Node.js 22.12 or later and npm. The first run needs an internet connection to download the locked frontend dependencies.

From the repository root, run:

```sh
node demo/run.mjs
```

The command opens [Research Coverage with the first example loaded](http://127.0.0.1:5173/research-coverage?example=below-floor). This walkthrough runs in the browser with synthetic data and requires no PostgreSQL, API credentials, or private artifacts.

1. The first example starts with 28 labeled markets at 12 hours and 17 at 24 hours. The 12-hour horizon clears the 20-market minimum.
2. Click **Show both horizons passing**. The 24-hour count rises to 23, so both horizons pass. The page shows **Model evaluation is pending**.
3. In a second terminal at the repository root, run the no-change example:

   ```sh
   node demo/run.mjs --baseline 40 48
   ```

   The inputs are the starting and observed prices in percent. The benchmark predicts 40%, and the command reports an absolute error of 8.0 percentage points. Try changing either input to reproduce a different error.

Stop the dashboard with `Ctrl+C`. If port 5173 is in use, set `ORCA_DEMO_PORT` to a free port before running the command. Use the URL printed in the terminal if the browser does not open automatically.

## Research scope

The built-in synthetic examples demonstrate data coverage. Open the standard Research Coverage page without the example link to upload a manifest manually. The example executes the fixed no-change rule for one synthetic observation. The project has yet to establish whether whale activity improves forecasts. For the full application with a database, follow [local setup](../docs/SETUP_LOCAL.md). For repository-level checks, run `bash scripts/verify_repository.sh`.
