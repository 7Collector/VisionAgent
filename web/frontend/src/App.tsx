import { BrowserRouter, Route, Routes } from "react-router-dom";
import "./App.css";
import { AllRuns } from "./components/AllRuns";
import { AppShell } from "./components/AppShell";
import { AuditsHome } from "./components/AuditsHome";
import { AuditView } from "./components/AuditView";
import { Dashboard } from "./components/Dashboard";
import { Landing } from "./components/Landing";
import { NewProject } from "./components/NewProject";
import { ProjectDetail } from "./components/ProjectDetail";
import { RunView } from "./components/RunView";

function App() {
  return (
    <BrowserRouter>
      <Routes>
        <Route path="/" element={<Landing />} />
        <Route path="/app" element={<AppShell />}>
          <Route index element={<AuditsHome />} />
          <Route path="audits/:auditId" element={<AuditView />} />
          <Route path="projects" element={<Dashboard />} />
          <Route path="runs" element={<AllRuns />} />
          <Route path="projects/new" element={<NewProject />} />
          <Route path="projects/:projectId" element={<ProjectDetail />} />
          <Route path="runs/:runId" element={<RunView />} />
        </Route>
      </Routes>
    </BrowserRouter>
  );
}

export default App;
