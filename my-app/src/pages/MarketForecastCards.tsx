import type { MarketProfileMlPredictionCase, MarketProfileMlPredictionTrend } from "../lib/api";
import { isNoChangeBaseline } from "../lib/marketForecastSource";
import "./MarketForecastCards.css";

type Horizon = "12h" | "24h";
export type MarketForecastHorizon = { horizon: Horizon; row?: MarketProfileMlPredictionCase };

function displayQuote(value: number | null | undefined) {
  return typeof value === "number" && Number.isFinite(value) ? `${value.toFixed(1)}%` : "Unavailable";
}

function displayTime(value: string | null | undefined) {
  if (!value) return null;
  const date = new Date(value);
  if (!Number.isFinite(date.getTime())) return null;
  return new Intl.DateTimeFormat(undefined, {
    month: "short",
    day: "numeric",
    hour: "numeric",
    minute: "2-digit",
    timeZone: "UTC",
    timeZoneName: "short",
  }).format(date);
}

function isLiveQuote(row: MarketProfileMlPredictionCase) {
  return row.prediction_timeline_source === "polymarket_gamma_live_current_odds";
}

function savedForecastEvidence(row: MarketProfileMlPredictionCase) {
  if (typeof row.actual_future_odds_pct === "number" && Number.isFinite(row.actual_future_odds_pct)) {
    return `Observed target quote: ${displayQuote(row.actual_future_odds_pct)}.`;
  }
  return "No observed target quote is recorded for this forecast.";
}

function ForecastCard({
  horizon,
  row,
  modelName,
  marketClosed,
}: MarketForecastHorizon & {
  modelName?: string | null;
  marketClosed: boolean;
}) {
  const horizonName = horizon === "12h" ? "12-hour forecast" : "24-hour forecast";
  if (!row) {
    return (
      <article className="market-forecast-card">
        <h3>{horizonName}</h3>
        <strong>Unavailable</strong>
        <p>No forecast or usable quote is available for this outcome and horizon.</p>
      </article>
    );
  }

  const baseline = isNoChangeBaseline(row);
  const archived = marketClosed || row.live_polymarket_closed === true;
  const liveQuote = isLiveQuote(row);
  const future = baseline
    ? row.current_odds_pct
    : row.model_predicted_future_odds_pct ?? (archived && liveQuote ? null : row.predicted_future_odds_pct);
  const savedDelta = row.model_predicted_delta_pts;
  // The live overlay may replace current odds with a newer quote, so recover the starting quote from the
  // original saved prediction only when the payload provides an original model change as well.
  const start = baseline || !liveQuote
    ? row.current_odds_pct
    : typeof future === "number" && typeof savedDelta === "number" ? future - savedDelta : null;
  const time = displayTime(baseline && liveQuote
    ? row.live_polymarket_updated_at
    : row.observation_time || row.prediction_start_time);
  const startLabel = baseline
    ? archived ? "Recorded quote" : liveQuote ? "Live quote" : "Latest recorded quote"
    : "Saved starting quote";
  const futureLabel = baseline ? "Carried-forward quote" : "Saved predicted quote";
  const status = baseline ? "No-change baseline" : "Saved model forecast";

  return (
    <article className="market-forecast-card">
      <div className="market-forecast-card-header">
        <h3>{horizonName}</h3>
        <span className="market-forecast-source">{status}</span>
      </div>
      <dl>
        <div><dt>{startLabel}</dt><dd>{displayQuote(start)}</dd></div>
        <div><dt>{futureLabel}</dt><dd>{displayQuote(future)}</dd></div>
      </dl>
      <p className="market-forecast-evidence">
        {baseline
          ? "Carries the quote forward unchanged. No model estimate or evaluation for this baseline is shown."
          : savedForecastEvidence(row)}
      </p>
      <p>{[
        archived ? "Archived market" : null,
        !baseline && modelName ? `Model: ${modelName}` : null,
        time ? `Quote time: ${time}` : null,
      ].filter(Boolean).join(" · ")}</p>
    </article>
  );
}

export default function MarketForecastCards({
  horizons,
  trend,
}: {
  horizons: MarketForecastHorizon[];
  trend: MarketProfileMlPredictionTrend;
}) {
  return (
    <div className="market-forecast-cards">
      {horizons.map(({ horizon, row }) => (
        <ForecastCard
          key={horizon}
          horizon={horizon}
          row={row}
          marketClosed={trend.live_polymarket_closed === true}
          modelName={trend.model_name}
        />
      ))}
    </div>
  );
}
