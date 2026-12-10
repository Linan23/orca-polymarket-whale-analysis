import type { MarketProfileMlPredictionCase } from "./api";

export function isNoChangeBaseline(row: MarketProfileMlPredictionCase) {
  return row.prediction_source === "current_odds_baseline";
}
