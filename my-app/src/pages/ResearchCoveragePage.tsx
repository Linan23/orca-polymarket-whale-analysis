import { useRef, useState, type ChangeEvent } from "react";
import { Link, useSearchParams } from "react-router-dom";
import TopNavbar from "../homepage/TopNavbar";
import {
  COVERAGE_HORIZONS,
  parseProspectiveCoverage,
  type ProspectiveCoverage,
} from "../lib/prospectiveCoverage";
import "./ResearchCoveragePage.css";

const MAX_MANIFEST_BYTES = 1024 * 1024;

function demoCoverage(conditions: number, rows: number): ProspectiveCoverage {
  const floor = 20;
  return {
    split: "validation",
    synthetic_demo: true,
    release_utc: "2026-12-01T01:00:00Z",
    minimum_target_markets: floor,
    target_coverage: {
      "12h": { conditions: 28, rows: 54, meets_floor: true },
      "24h": { conditions, rows, meets_floor: conditions >= floor },
    },
  };
}

const DEMO_COVERAGE = {
  "below-floor": demoCoverage(17, 31),
  "floor-met": demoCoverage(23, 39),
};

type ImportState =
  | { status: "empty" | "loading" | "error" }
  | { status: "ready"; coverage: ProspectiveCoverage };

const utcFormatter = new Intl.DateTimeFormat("en", {
  year: "numeric",
  month: "short",
  day: "numeric",
  hour: "2-digit",
  minute: "2-digit",
  timeZone: "UTC",
  timeZoneName: "short",
});

function CoverageSummary({ coverage }: { coverage: ProspectiveCoverage }) {
  const floor = coverage.minimum_target_markets;
  const chartMax = Math.max(floor, ...COVERAGE_HORIZONS.map((horizon) => coverage.target_coverage[horizon].conditions));
  return (
    <section aria-labelledby="coverage-split-title">
      <header className="coverage-split-header">
        <div>
          <h2 id="coverage-split-title">{coverage.split === "validation" ? "Validation coverage" : "Holdout coverage"}</h2>
          {coverage.synthetic_demo ? (
            <p>Synthetic data for demonstration</p>
          ) : (
            <p>
              Release <time dateTime={coverage.release_utc}>{utcFormatter.format(new Date(coverage.release_utc))}</time>
            </p>
          )}
        </div>
        <p>{floor.toLocaleString()} labeled markets required per horizon</p>
      </header>
      <div className="coverage-horizon-grid">
        {COVERAGE_HORIZONS.map((horizon) => {
          const { rows, conditions, meets_floor: meetsFloor } = coverage.target_coverage[horizon];
          return (
            <article className="coverage-horizon-card" key={horizon}>
              <header>
                <h3>{horizon === "12h" ? "12-hour horizon" : "24-hour horizon"}</h3>
                <span className={meetsFloor ? "coverage-floor-met" : "coverage-floor-short"}>
                  {meetsFloor ? "Coverage floor met" : "Below coverage floor"}
                </span>
              </header>
              <p className="coverage-market-count">
                <strong>{conditions.toLocaleString()}</strong> labeled markets
              </p>
              <div className="coverage-meter" aria-hidden="true">
                <div style={{ width: `${conditions / chartMax * 100}%` }} />
                <span style={{ left: `min(${floor / chartMax * 100}%, calc(100% - 2px))` }} />
              </div>
              <p className="coverage-label-rows">{rows.toLocaleString()} labeled rows</p>
            </article>
          );
        })}
      </div>
    </section>
  );
}

export default function ResearchCoveragePage() {
  const chooser = useRef<HTMLInputElement>(null);
  const [state, setState] = useState<ImportState>({ status: "empty" });
  const [searchParams] = useSearchParams();
  const example = searchParams.get("example");
  const isDemo = example === "below-floor" || example === "floor-met";
  const coverage = isDemo ? DEMO_COVERAGE[example] : state.status === "ready" ? state.coverage : null;


  async function loadManifest(event: ChangeEvent<HTMLInputElement>) {
    const file = event.currentTarget.files?.[0];
    event.currentTarget.value = "";
    if (!file) return;

    setState({ status: "loading" });
    try {
      if (file.size > MAX_MANIFEST_BYTES) {
        setState({ status: "error" });
        return;
      }
      const coverage = parseProspectiveCoverage(JSON.parse(await file.text()));
      setState(coverage ? { status: "ready", coverage } : { status: "error" });
    } catch {
      setState({ status: "error" });
    }
  }

  return (
    <div className="page">
      <TopNavbar />
      <main className="research-coverage">
        <header className="research-coverage-header">
          <div>
            <h1>Research coverage</h1>
            <p>Prospective price data for the 12-hour and 24-hour evaluation horizons.</p>
          </div>
          {isDemo ? (
            <Link className="home-secondary-button" to={example === "below-floor" ? "?example=floor-met" : "?example=below-floor"}>
              {example === "below-floor" ? "Show both horizons passing" : "Show 24-hour coverage shortfall"}
            </Link>
          ) : (
            <div>
              <input ref={chooser} type="file" accept=".json,application/json" onChange={(event) => void loadManifest(event)} hidden />
              <button
                type="button"
                className="home-secondary-button"
                disabled={state.status === "loading"}
                onClick={() => chooser.current?.click()}
              >
                Load coverage manifest
              </button>
            </div>
          )}
        </header>
        {!isDemo && state.status === "error" && (
          <p className="status-panel error-panel" role="alert">
            Choose the aggregate JSON manifest from the prospective export. The file must be 1 MB or smaller.
          </p>
        )}
        {!isDemo && state.status === "loading" && <p className="status-panel" role="status">Reading the selected manifest...</p>}
        {!isDemo && state.status === "empty" && (
          <section className="status-panel" aria-labelledby="coverage-pending-title">
            <h2 id="coverage-pending-title">Evaluation pending</h2>
            <p>Load an exported coverage manifest to see labeled market counts and the coverage floor for each horizon.</p>
          </section>
        )}
        {coverage && (
          <div aria-live="polite">
            <CoverageSummary coverage={coverage} />
            <p className="coverage-feasibility-note">These counts describe data coverage. Model evaluation is pending.</p>
          </div>
        )}
      </main>
    </div>
  );
}
