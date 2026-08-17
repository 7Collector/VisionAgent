import { Link } from "react-router-dom";
import { Icon } from "../umbra";
import "./Landing.css";

const FEATURES = [
  {
    icon: "route",
    title: "Missions, not one-shot runs",
    body: "Give a workflow a long-term goal once. Every session picks up the plan, notes, and findings the last one left behind.",
  },
  {
    icon: "smartphone",
    title: "A real device, real signal",
    body: "The agent sees an actual screenshot and UI hierarchy every turn, and acts through the same taps and scrolls a person would use.",
  },
  {
    icon: "shield-check",
    title: "Safety by construction",
    body: "No shell access anywhere in the loop. Every action is a named, validated operation -- packages allowlisted, coordinates clamped, keys enum-checked.",
  },
];

export function Landing() {
  return (
    <div className="landing">
      <nav className="landing-nav">
        <Link to="/" className="brand">
          <span className="brand-mark" />
          VisionAgent
        </Link>
        <div className="landing-nav-actions">
          <Link to="/app" className="u-btn u-btn--tertiary u-btn--sm">
            Console
          </Link>
          <Link to="/app/projects/new" className="u-btn u-btn--primary u-btn--sm">
            Start a project
          </Link>
        </div>
      </nav>

      <section className="landing-section hero">
        <span className="u-eyebrow">Autonomous UI testing</span>
        <h1 className="u-display-lg hero-title">Ship native apps with confidence</h1>
        <p className="u-body-lg hero-subhead">
          VisionAgent drives a real device through your app the way a careful tester would -- exploring, verifying,
          and filing findings against a goal you describe in plain language. Regressions block the report, not the
          customer.
        </p>
        <div className="hero-actions">
          <Link to="/app/projects/new" className="u-btn u-btn--primary u-btn--lg">
            Start a project
          </Link>
          <Link to="/app" className="u-btn u-btn--secondary u-btn--lg">
            View dashboard
          </Link>
        </div>

        <div className="hero-mockup u-card u-card--screenshot">
          <div className="mockup-window">
            <div className="mockup-window-bar">
              <span className="mockup-window-title">Checkout flow · Acme Shopping</span>
              <span className="u-badge u-badge--accent">
                <span className="u-badge__dot" />
                running
              </span>
            </div>
            <div className="mockup-window-body">
              <div className="mockup-device">
                <div className="mockup-device-bar" style={{ width: "60%" }} />
                <div className="mockup-device-bar" style={{ width: "40%" }} />
                <div className="mockup-device-block" />
              </div>
              <div className="mockup-feed">
                <div className="mockup-turn">
                  <p className="mockup-turn-text">
                    Shipping form is visible now. Typing the address fields one by one.
                  </p>
                  <div className="mockup-chip-row">
                    <span className="mockup-chip">type · street</span>
                    <span className="mockup-chip">type · zip</span>
                  </div>
                  <div className="mockup-finding">
                    <Icon name="alert-triangle" size={12} />
                    Zip field accepts letters with no validation error
                  </div>
                </div>
                <div className="mockup-turn">
                  <p className="mockup-turn-text">Reached the review screen. Total matches the cart -- placing the order.</p>
                  <div className="mockup-chip-row">
                    <span className="mockup-chip">tap · "Place order"</span>
                    <span className="mockup-chip">finish · pass</span>
                  </div>
                </div>
              </div>
            </div>
          </div>
        </div>
      </section>

      <section className="landing-section">
        <div className="section-head">
          <span className="u-eyebrow">How it works</span>
          <h2 className="u-headline section-title">One mission, many sessions</h2>
        </div>
        <div className="feature-grid">
          {FEATURES.map((f) => (
            <div className="u-card feature-card" key={f.title}>
              <Icon name={f.icon} size={18} className="feature-card-icon" />
              <div className="feature-card-title">{f.title}</div>
              <p className="u-body-sm feature-card-body">{f.body}</p>
            </div>
          ))}
        </div>
      </section>

      <section className="landing-section">
        <div className="cta-banner u-card u-card--featured">
          <h2 className="u-headline">Give it a goal. Watch it work.</h2>
          <p className="u-body-sm feature-card-body">Set up a project and start your first session in under a minute.</p>
          <Link to="/app/projects/new" className="u-btn u-btn--primary u-btn--md">
            Start a project
          </Link>
        </div>
      </section>

      <footer className="landing-footer">
        <span className="brand">
          <span className="brand-mark" />
          VisionAgent
        </span>
        <span className="u-caption">Internal testing tool.</span>
      </footer>
    </div>
  );
}
