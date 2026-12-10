import { Link } from "react-router-dom";
import HomepageSummaryCards from "../homepage/HomepageSummaryCards";
import PolymarketNewsGallery from "../homepage/PolymarketNewsGallery";
import ResearchAnalyticsSection from "../homepage/ResearchAnalyticsSection";
import TopNavbar from "../homepage/TopNavbar";
import { useApiData } from "../hooks/useApiData";
import { fetchHomeSummary } from "../lib/api";

const countFormat = new Intl.NumberFormat("en-US");
const ingestTimeFormat = new Intl.DateTimeFormat("en-GB", {
  dateStyle: "medium",
  timeStyle: "short",
  timeZone: "UTC",
});

function displayCount(value: number | null | undefined) {
  return typeof value === "number" && Number.isSafeInteger(value) && value >= 0
    ? countFormat.format(value)
    : "Unavailable";
}

function DashboardActivityCard() {
  const { data: summary, loading, error } = useApiData(fetchHomeSummary);
  const polymarket = summary?.platform_coverage?.find(
    (entry) => entry.platform_name.trim().toLowerCase() === "polymarket",
  );
  const hasWhaleScores = Boolean(summary?.scoring_version);
  const stats = [
    { label: "Trusted whales", value: hasWhaleScores ? summary?.trusted_whales : null },
    { label: "Whales tracked", value: hasWhaleScores ? summary?.whales_detected : null },
    { label: "Indexed Polymarket transactions", value: polymarket?.transaction_count },
  ];
  const ingestTime = summary?.last_successful_ingest_at ? new Date(summary.last_successful_ingest_at) : null;
  const hasIngestTime = ingestTime !== null && Number.isFinite(ingestTime.getTime());
  const label = summary?.is_stale ? "Stale dashboard snapshot" : "Dashboard snapshot";
  const status = loading ? "Loading dashboard counts…" : error || !summary ? "Dashboard counts unavailable." : null;

  return (
    <section className="home-hero-card" aria-labelledby="dashboard-activity-heading" aria-busy={loading}>
      <p className="home-card-label">{label}</p>
      <h2 id="dashboard-activity-heading">Tracking summary</h2>
      {stats.map(({ label, value }) => (
        <div className="signal-line" key={label}>
          <span>{label}</span>
          <strong>{loading ? "—" : displayCount(value)}</strong>
        </div>
      ))}
      {status && <p className="home-snapshot-status" role="status">{status}</p>}
      {!status && (
        <p className="home-snapshot-status">
          {hasIngestTime ? (
            <>Last successful ingest <time dateTime={ingestTime.toISOString()}>{ingestTimeFormat.format(ingestTime)} UTC</time>.</>
          ) : "Last successful ingest time unavailable."}
        </p>
      )}
    </section>
  );
}

export default function HomePage() {
  return (
    <div className="page page-home home-dashboard">
      <TopNavbar />

      <section className="home-hero">
        <div className="home-hero-copy">
          <p className="eyebrow">Orca Polymarkets</p>
          <h1>Track whales before the market moves.</h1>
          <p>
            Monitor whale activity, follow market signals, and understand
            Polymarket behavior with Orca.
          </p>

          <div className="home-hero-actions">
            <a href="#research" className="home-primary-button">
              View Research
            </a>
            <a href="/definitions" className="home-secondary-button">
              Learn Terms
            </a>
            <Link to="/research-coverage" className="home-secondary-button">
              Research Coverage
            </Link>
          </div>
        </div>

        <DashboardActivityCard />
      </section>

      <PolymarketNewsGallery />
      <HomepageSummaryCards />

      <div id="research">
        <ResearchAnalyticsSection persistTimeframePreference />
      </div>
    </div>
  );
}