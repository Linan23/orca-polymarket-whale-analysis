import { spawnSync } from "node:child_process";
import { mkdirSync, writeFileSync } from "node:fs";
import { fileURLToPath } from "node:url";

const [mode, ...values] = process.argv.slice(2);

if (mode === "--baseline" && values.length === 2 && values.every(isPercentage)) {
  const [startingPrice, observedPrice] = values.map(Number);
  const forecastPrice = startingPrice;
  console.log("Synthetic example — 12-hour no-change benchmark");
  console.log(`Starting price: ${startingPrice}%`);
  console.log(`Predicted price: ${forecastPrice}%`);
  console.log(`Observed price: ${observedPrice}%`);
  console.log(`Absolute error: ${Math.abs(observedPrice - forecastPrice).toFixed(1)} percentage points`);
} else if (mode === undefined) {
  startDashboard();
} else {
  console.error("Usage: node demo/run.mjs [--baseline STARTING_PERCENT OBSERVED_PERCENT]");
  process.exitCode = 1;
}

function isPercentage(value) {
  const number = Number(value);
  return value.trim() !== "" && Number.isFinite(number) && number >= 0 && number <= 100;
}

function startDashboard() {
  const port = Number(process.env.ORCA_DEMO_PORT ?? 5173);
  if (!Number.isInteger(port) || port < 1 || port > 65535) {
    console.error("ORCA_DEMO_PORT must be an integer from 1 to 65535.");
    process.exitCode = 1;
    return;
  }
  const fixtureDir = new URL("../data_platform/runtime/public-demo/", import.meta.url);
  mkdirSync(fixtureDir, { recursive: true });
  writeManifest("synthetic-coverage-below-floor.json", 17, 31);
  writeManifest("synthetic-coverage-floor-met.json", 23, 39);
  console.log("Synthetic manifests:", fileURLToPath(fixtureDir));
  runNpm(["ci", "--no-audit", "--no-fund"]);
  console.log(`Research Coverage: http://127.0.0.1:${port}/research-coverage`);
  runNpm(["run", "dev", "--", "--host", "127.0.0.1", "--port", String(port), "--strictPort", "--open", "/research-coverage"]);

  function writeManifest(name, markets, rows) {
    const floor = 20;
    const manifest = {
      description: "Synthetic data for demonstration. Counts and release timestamp are illustrative.",
      dataset_version: "prospective_pooled_price_v1",
      synthetic_demo: true,
      training_approved: false,
      split: "validation",
      release_utc: "2026-12-01T01:00:00Z",
      minimum_target_markets: floor,
      target_coverage: {
        "12h": { rows: 54, conditions: 28, meets_floor: true },
        "24h": { rows, conditions: markets, meets_floor: markets >= floor },
      },
    };
    writeFileSync(new URL(name, fixtureDir), JSON.stringify(manifest, null, 2) + "\n");
  }
}

function runNpm(args) {
  const windows = process.platform === "win32";
  const result = spawnSync(windows ? "npm.cmd" : "npm", args, {
    cwd: new URL("../my-app/", import.meta.url),
    shell: windows,
    stdio: "inherit",
  });
  if (result.error) console.error(result.error.message);
  if (result.status !== 0) process.exit(result.status ?? 1);
}
