import { useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import { ApiError, createProject } from "../api";
import { ProjectForm, type ProjectFormValues } from "./ProjectForm";

export function NewProject() {
  const navigate = useNavigate();
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const handleSubmit = async (values: ProjectFormValues) => {
    setSubmitting(true);
    setError(null);
    try {
      const project = await createProject(values);
      navigate(`/app/projects/${project.id}`);
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "Failed to create project");
      setSubmitting(false);
    }
  };

  return (
    <>
      <div className="page-header">
        <div>
          <Link to="/app" className="breadcrumb">
            ← Projects
          </Link>
          <h1 className="page-title">New project</h1>
          <p className="page-subtitle">Define a mission once -- every session run against it builds on the last.</p>
        </div>
      </div>
      <ProjectForm submitLabel="Create project" submitting={submitting} error={error} onSubmit={handleSubmit} />
    </>
  );
}
