import { Link } from "react-router-dom";
import "./Landing.css";

const FEATURES = [
  {
    title: "Missions, not one-shot runs",
    body: "Give a project a long-term goal once. Every session picks up the plan, notes, and findings the last one left behind instead of starting over.",
  },
  {
    title: "A real device, real signal",
    body: "The agent sees an actual screenshot and UI hierarchy on every turn, and acts through the same taps, scrolls, and text input a person would use.",
  },
  {
    title: "Safety by construction",
    body: "There is no shell access anywhere in the loop. Every action is a named, validated operation — packages allowlisted, coordinates clamped, keys enum-checked.",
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
          <Link to="/app" className="btn btn-secondary">
            Sign in
          </Link>
          <Link to="/app/projects/new" className="btn btn-primary">
            Get started
          </Link>
        </div>
      </nav>

      <section className="landing-section hero">
        <span className="eyebrow">Autonomous UI testing</span>
        <h1 className="hero-title">Ship native apps with confidence</h1>
        <p className="hero-subhead">
          VisionAgent drives a real device through your app the way a careful tester would — exploring, verifying, and
          filing findings against a goal you describe in plain language. No scripts to maintain.
        </p>
        <div className="hero-actions">
          <Link to="/app/projects/new" className="btn btn-primary">
            Start a project
          </Link>
          <Link to="/app" className="btn btn-secondary">
            View dashboard
          </Link>
        </div>

        <div className="mockup-panel">
          <div className="mockup-device">
            <div className="mockup-device-bar w-60" />
            <div className="mockup-device-bar w-40" />
            <div className="mockup-device-block" />
          </div>
          <div className="mockup-timeline">
            <div className="mockup-timeline-row">
              <span className="mockup-timeline-dot accent" />
              <span className="mockup-timeline-text">
                <strong>update_plan</strong> &mdash; decomposed mission into 4 steps
              </span>
            </div>
            <div className="mockup-timeline-row">
              <span className="mockup-timeline-dot accent" />
              <span className="mockup-timeline-text">
                <strong>tap</strong> element 12 &mdash; "Apply promo code"
              </span>
            </div>
            <div className="mockup-timeline-row">
              <span className="mockup-timeline-dot pass" />
              <span className="mockup-timeline-text">
                <strong>report_finding</strong> &mdash; promo field silently no-ops on invalid codes
              </span>
            </div>
            <div className="mockup-timeline-row">
              <span className="mockup-timeline-dot pass" />
              <span className="mockup-timeline-text">
                <strong>finish</strong> &mdash; pass, checkout reachable end to end
              </span>
            </div>
          </div>
        </div>
      </section>

      <section className="landing-section">
        <div className="section-head">
          <span className="eyebrow">How it works</span>
          <h2 className="section-title">One mission, many sessions</h2>
        </div>
        <div className="feature-grid">
          {FEATURES.map((f) => (
            <div className="card" key={f.title}>
              <div className="feature-card-title">{f.title}</div>
              <p className="feature-card-body">{f.body}</p>
            </div>
          ))}
        </div>
      </section>

      <section className="landing-section">
        <div className="cta-banner">
          <h2>Give it a goal. Watch it work.</h2>
          <p className="feature-card-body">Set up a project and start your first session in under a minute.</p>
          <Link to="/app/projects/new" className="btn btn-primary">
            Start a project
          </Link>
        </div>
      </section>

      <footer className="landing-footer">
        <span className="brand">
          <span className="brand-mark" />
          VisionAgent
        </span>
        <span>Internal testing tool.</span>
      </footer>
    </div>
  );
}
