from __future__ import annotations

from pathlib import Path

import pytest

from visionagent.core.models import Finding, Severity, Verdict
from visionagent.core.projects import (
    Credential,
    PlanStep,
    ProjectNotFoundError,
    ProjectStore,
    RunRecord,
    render_brief,
)


@pytest.fixture
def store(tmp_path: Path) -> ProjectStore:
    return ProjectStore(tmp_path / "projects")


class TestProjectStoreCrud:
    def test_create_then_get_round_trips(self, store: ProjectStore) -> None:
        created = store.create(name="Checkout", long_term_goal="Test checkout end to end")
        fetched = store.get(created.id)
        assert fetched == created

    def test_get_missing_raises(self, store: ProjectStore) -> None:
        with pytest.raises(ProjectNotFoundError):
            store.get("nope")

    def test_list_sorted_by_updated_at_newest_first(self, store: ProjectStore) -> None:
        first = store.create(name="A", long_term_goal="a")
        second = store.create(name="B", long_term_goal="b")
        assert [p.id for p in store.list()] == [second.id, first.id]

    def test_list_empty_dir_returns_empty(self, tmp_path: Path) -> None:
        store = ProjectStore(tmp_path / "does-not-exist")
        assert store.list() == []

    def test_update_merges_fields_and_bumps_updated_at(self, store: ProjectStore) -> None:
        project = store.create(name="Checkout", long_term_goal="old goal")
        updated = store.update(project.id, long_term_goal="new goal")
        assert updated.long_term_goal == "new goal"
        assert updated.name == "Checkout"  # untouched fields survive
        assert updated.updated_at >= project.updated_at
        assert store.get(project.id).long_term_goal == "new goal"

    def test_delete_removes_project(self, store: ProjectStore) -> None:
        project = store.create(name="Checkout", long_term_goal="goal")
        store.delete(project.id)
        with pytest.raises(ProjectNotFoundError):
            store.get(project.id)

    def test_delete_missing_raises(self, store: ProjectStore) -> None:
        with pytest.raises(ProjectNotFoundError):
            store.delete("nope")

    def test_create_persists_credentials(self, store: ProjectStore) -> None:
        project = store.create(
            name="Checkout",
            long_term_goal="goal",
            credentials=[Credential(key="username", value="qa@example.com")],
        )
        assert store.get(project.id).credentials == [Credential(key="username", value="qa@example.com")]


class TestRunMemory:
    def _record(self, run_id: str, verdict: Verdict = Verdict.PASS) -> RunRecord:
        return RunRecord(run_id=run_id, started_at=0.0, verdict=verdict, summary=f"summary for {run_id}")

    def test_append_run_record_grows_memory(self, store: ProjectStore) -> None:
        project = store.create(name="Checkout", long_term_goal="goal")
        updated = store.append_run_record(project.id, self._record("run-1"))
        assert [r.run_id for r in updated.memory] == ["run-1"]
        assert [r.run_id for r in store.get(project.id).memory] == ["run-1"]

    def test_memory_capped_at_ten_keeping_most_recent(self, store: ProjectStore) -> None:
        project = store.create(name="Checkout", long_term_goal="goal")
        for i in range(12):
            store.append_run_record(project.id, self._record(f"run-{i}"))
        final = store.get(project.id)
        assert len(final.memory) == 10
        assert [r.run_id for r in final.memory] == [f"run-{i}" for i in range(2, 12)]


class TestRenderBrief:
    def test_fresh_project_only_has_mission(self, store: ProjectStore) -> None:
        project = store.create(name="Checkout", long_term_goal="Test checkout end to end")
        brief = render_brief(project)
        assert brief == "MISSION: Test checkout end to end"

    def test_includes_standing_instructions_when_present(self, store: ProjectStore) -> None:
        project = store.create(
            name="Checkout", long_term_goal="goal", instructions="Always test on the staging build."
        )
        brief = render_brief(project)
        assert "STANDING INSTRUCTIONS:\n  Always test on the staging build." in brief

    def test_omits_instructions_section_when_blank(self, store: ProjectStore) -> None:
        project = store.create(name="Checkout", long_term_goal="goal", instructions="   ")
        assert "STANDING INSTRUCTIONS" not in render_brief(project)

    def test_includes_credentials(self, store: ProjectStore) -> None:
        project = store.create(
            name="Checkout",
            long_term_goal="goal",
            credentials=[Credential(key="username", value="qa@example.com"), Credential(key="password", value="hunter2")],
        )
        brief = render_brief(project)
        assert "CREDENTIALS:\n  username: qa@example.com\n  password: hunter2" in brief

    def test_includes_prior_sessions_and_carried_over_plan(self, store: ProjectStore) -> None:
        project = store.create(name="Checkout", long_term_goal="goal")
        project = store.append_run_record(
            project.id,
            RunRecord(
                run_id="run-1",
                started_at=0.0,
                verdict=Verdict.PASS,
                summary="Logged in and reached the cart",
                notes=["cart icon is top-right, easy to miss"],
                findings=[Finding(severity=Severity.HIGH, summary="promo code field silently no-ops")],
                plan=[
                    PlanStep(description="log in", status="done"),
                    PlanStep(description="apply promo code", status="blocked"),
                ],
            ),
        )
        brief = render_brief(project)
        assert "WHAT PREVIOUS SESSIONS ESTABLISHED:" in brief
        assert "[session 1, pass] Logged in and reached the cart" in brief
        assert "notes: cart icon is top-right, easy to miss" in brief
        assert "open findings: promo code field silently no-ops" in brief
        assert "CARRIED-OVER PLAN:\n  - [done] log in\n  - [blocked] apply promo code" in brief

    def test_no_carried_over_plan_section_when_latest_run_has_no_plan(self, store: ProjectStore) -> None:
        project = store.create(name="Checkout", long_term_goal="goal")
        record = RunRecord(run_id="run-1", started_at=0.0, verdict=Verdict.PASS, summary="ok")
        project = store.append_run_record(project.id, record)
        assert "CARRIED-OVER PLAN" not in render_brief(project)
