import { useEffect, useState } from "react";
import { Link, NavLink, Outlet, useLocation, useParams } from "react-router-dom";
import { listProjects } from "../api";
import type { Project } from "../types";
import { Button, Icon } from "../umbra";
import { NewAuditDrawer } from "./NewAuditDrawer";
import { QuickRunDrawer } from "./QuickRunDrawer";

export function AppShell() {
  const [projects, setProjects] = useState<Project[]>([]);
  const [quickRunOpen, setQuickRunOpen] = useState(false);
  const [auditOpen, setAuditOpen] = useState(false);
  const { projectId } = useParams<{ projectId: string }>();
  const location = useLocation();

  useEffect(() => {
    listProjects()
      .then(setProjects)
      .catch(() => {});
  }, []);

  return (
    <div className="app-shell">
      <aside className="sidebar">
        <Link to="/app" className="sidebar-brand">
          <span className="sidebar-brand-mark" />
          VisionAgent
        </Link>
        <nav className="sidebar-nav">
          <NavLink
            to="/app"
            end
            className={({ isActive }) =>
              `sidebar-link${isActive || location.pathname.startsWith("/app/audits") ? " active" : ""}`
            }
          >
            <Icon name="scan-search" size={13} />
            Audits
          </NavLink>
          <NavLink to="/app/projects" end className={({ isActive }) => `sidebar-link${isActive ? " active" : ""}`}>
            <Icon name="layout-grid" size={13} />
            Projects
          </NavLink>
          <NavLink to="/app/runs" className={({ isActive }) => `sidebar-link${isActive ? " active" : ""}`}>
            <Icon name="list-checks" size={13} />
            Goal runs
          </NavLink>
        </nav>
        <div className="sidebar-section">
          <div className="sidebar-section-head">
            <span className="u-eyebrow">Projects</span>
            <Link to="/app/projects/new" aria-label="New project">
              <Icon name="plus" size={13} />
            </Link>
          </div>
          {projects.map((p) => (
            <Link
              key={p.id}
              to={`/app/projects/${p.id}`}
              className={`sidebar-project${p.id === projectId ? " active" : ""}`}
              title={p.name}
            >
              {p.name}
            </Link>
          ))}
        </div>
        <div className="sidebar-spacer" />
      </aside>

      <div className="console-main">
        <header className="topbar">
          <span className="topbar-spacer" />
          <Button variant="tertiary" size="sm" icon="zap" onClick={() => setQuickRunOpen(true)}>
            Goal run
          </Button>
          <Link to="/app/projects/new" className="u-btn u-btn--secondary u-btn--sm">
            <Icon name="plus" size={13} />
            New project
          </Link>
          <Button variant="primary" size="sm" icon="scan-search" onClick={() => setAuditOpen(true)}>
            New audit
          </Button>
        </header>
        <div className="container">
          <Outlet />
        </div>
      </div>

      {quickRunOpen && <QuickRunDrawer onClose={() => setQuickRunOpen(false)} />}
      {auditOpen && <NewAuditDrawer projectId={projectId} onClose={() => setAuditOpen(false)} />}
    </div>
  );
}
