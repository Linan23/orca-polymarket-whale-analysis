import TopNavbar from "../homepage/TopNavbar";

const goals = [
  {
    title: "Study whale activity",
    description:
      "Examine how high-volume traders participate in Polymarket and how their past activity can be measured.",
  },
  {
    title: "Compare price forecasts",
    description:
      "Test whether whale activity adds predictive information for 12-hour and 24-hour price changes beyond a no-change forecast and a simple price-based model.",
  },
  {
    title: "Show the evidence",
    description:
      "Make data coverage, sample sizes and uncertainty visible so readers can judge which conclusions the research supports.",
  },
];

const audiences = [
  {
    name: "Researchers",
    description:
      "Explore prediction market data, review how forecasts are evaluated, and assess whether the results generalize across markets and time periods.",
  },
  {
    name: "Risk analysts",
    description:
      "Review coverage and uncertainty before deciding whether a market signal is worth investigating.",
  },
  {
    name: "Casual users",
    description:
      "Learn how Polymarket prices move, what whale activity means, and how to read the dashboard’s charts and coverage summaries.",
  },
];

const authors = [
  {
    name: "Anthony",
    description:
      "Leads the project, plans the research and dashboard work, and helps implement the analysis tools and dashboard.",
  },
  {
    name: "Noah",
    description:
      "Contributes to the research, helps prepare and review the data, and works on the project presentation.",
  },
  {
    name: "Uday",
    description:
      "Helps investigate the research question, works with the data, and contributes to the project presentation.",
  },
];

export default function AboutUsPage() {
  return (
    <div className="page page-about">
      <TopNavbar />

      <section className="definitions-hero">
        <div className="definitions-hero-inner">
          <p className="eyebrow">Orca Polymarkets</p>
          <h1>About the research dashboard</h1>
          <p>
            This project studies whether activity by high-volume Polymarket
            traders helps predict price changes over the next 12 and 24 hours.
          </p>
        </div>
      </section>

      <section className="about-purpose-section">
        <div className="about-purpose-inner">
          <p className="eyebrow">Research purpose</p>
          <h2>Can whale activity improve short-term forecasts?</h2>
          <p>
            We use information recorded before each prediction to test whether
            adding trader activity improves price-based forecasts. The
            dashboard shows how much evidence is available for each horizon.
          </p>
        </div>
      </section>

      <section className="about-panel-section">
        <div className="about-panel">
          <div className="about-panel-header">
            <h2>Project goals</h2>
          </div>

          <div className="about-card-grid">
            {goals.map((goal) => (
              <div className="about-info-card" key={goal.title}>
                <h3>{goal.title}</h3>
                <p>{goal.description}</p>
              </div>
            ))}
          </div>
        </div>
      </section>

      <section className="about-panel-section about-panel-section-alt">
        <div className="about-panel">
          <div className="about-panel-header">
            <h2>Who the research is for</h2>
          </div>

          <div className="about-list">
            {audiences.map((audience) => (
              <div className="about-list-row" key={audience.name}>
                <h3>{audience.name}</h3>
                <p>{audience.description}</p>
              </div>
            ))}
          </div>
        </div>
      </section>

      <section className="about-crew-section" aria-labelledby="about-crew-title">
        <div className="about-crew-inner">
          <div className="about-panel-header about-crew-header">
            <h2 id="about-crew-title">Aboard our ship</h2>
            <p>We worked together on the research, analysis, and dashboard.</p>
          </div>

          <ul className="about-crew-grid">
            {authors.map(({ name, description }) => (
              <li className="about-crew-card" key={name}>
                <h3>{name}</h3>
                <p>{description}</p>
              </li>
            ))}
          </ul>
        </div>
      </section>
    </div>
  );
}
