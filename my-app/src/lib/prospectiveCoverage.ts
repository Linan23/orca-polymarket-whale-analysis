export const COVERAGE_HORIZONS = ["12h", "24h"] as const;
type Horizon = (typeof COVERAGE_HORIZONS)[number];

interface TargetCoverage {
  rows: number;
  conditions: number;
  meets_floor: boolean;
}

export interface ProspectiveCoverage {
  split: "validation" | "holdout";
  synthetic_demo: boolean;
  release_utc: string;
  minimum_target_markets: number;
  target_coverage: Record<Horizon, TargetCoverage>;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function isCount(value: unknown): value is number {
  return typeof value === "number" && Number.isSafeInteger(value) && value >= 0;
}

function isUtcTimestamp(value: unknown): value is string {
  if (typeof value !== "string" || !/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|\+00:00)$/.test(value)) {
    return false;
  }
  const parsed = new Date(value);
  return Number.isFinite(parsed.getTime()) && parsed.toISOString().slice(0, 19) === value.slice(0, 19);
}

function parseHorizon(value: unknown, floor: number): TargetCoverage | null {
  if (!isRecord(value)) return null;
  const { rows, conditions, meets_floor } = value;
  if (
    !isCount(rows) || !isCount(conditions) || conditions > rows ||
    (rows > 0 && conditions === 0) || meets_floor !== (conditions >= floor)
  ) {
    return null;
  }
  return { rows, conditions, meets_floor };
}

export function parseProspectiveCoverage(value: unknown): ProspectiveCoverage | null {
  if (!isRecord(value)) return null;
  const { split, release_utc, minimum_target_markets, target_coverage } = value;
  if (
    value.dataset_version !== "prospective_pooled_price_v1" || value.training_approved !== false ||
    (split !== "validation" && split !== "holdout") || !isUtcTimestamp(release_utc) ||
    !isCount(minimum_target_markets) || minimum_target_markets === 0 || !isRecord(target_coverage) ||
    Object.keys(target_coverage).length !== COVERAGE_HORIZONS.length
  ) {
    return null;
  }
  const twelveHour = parseHorizon(target_coverage["12h"], minimum_target_markets);
  const twentyFourHour = parseHorizon(target_coverage["24h"], minimum_target_markets);
  if (!twelveHour || !twentyFourHour) return null;

  return {
    split,
    synthetic_demo: value.synthetic_demo === true,
    release_utc,
    minimum_target_markets,
    target_coverage: { "12h": twelveHour, "24h": twentyFourHour },
  };
}
