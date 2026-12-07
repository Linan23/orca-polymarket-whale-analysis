import { spawnSync } from "node:child_process";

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
  const demoPath = "/research-coverage?example=below-floor";
  runNpm(["ci", "--no-audit", "--no-fund"]);
  console.log(`Research Coverage: http://127.0.0.1:${port}${demoPath}`);
  runNpm(["run", "dev", "--", "--host", "127.0.0.1", "--port", String(port), "--strictPort", "--open", demoPath]);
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
