import { Link, NavLink, Outlet } from "react-router-dom";

export function AppShell() {
  return (
    <div className="app-shell">
      <nav className="top-nav">
        <div className="top-nav-left">
          <Link to="/app" className="brand">
            <span className="brand-mark" />
            VisionAgent
          </Link>
          <div className="top-nav-links">
            <NavLink to="/app" end className={({ isActive }) => (isActive ? "active" : "")}>
              Projects
            </NavLink>
          </div>
        </div>
        <div className="top-nav-right">
          <Link to="/" className="btn btn-tertiary btn-sm">
            Home
          </Link>
          <Link to="/app/projects/new" className="btn btn-primary btn-sm">
            New project
          </Link>
        </div>
      </nav>
      <div className="app-content">
        <div className="app-content-inner">
          <Outlet />
        </div>
      </div>
    </div>
  );
}
