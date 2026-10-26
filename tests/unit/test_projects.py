from __future__ import annotations

import json
from pathlib import Path

import pytest

from visionagent.core.models import Finding, Severity, Verdict
from visionagent.core.projects import (
    Credential,
    PlanStep,
    ProjectNotFoundError,
    ProjectStore,
    RunRecord,
    WorkflowNotFoundError,
    render_brief,
)


@pytest.fixture
def store(tmp_path: Path) -> ProjectStore:
    return ProjectStore(tmp_path / "projects")


class TestProjectStoreCrud:
    def test_create_then_get_round_trips(self, store: ProjectStore) -> None:
        created = store.create(name="Checkout", workflow_goal="Test checkout end to end")
        fetched = store.get(created.id)
        assert fetched == created

    def test_create_seeds_one_workflow(self, store: ProjectStore) -> None:
        project = store.create(name="Checkout", workflow_goal="Test checkout end to end")
        assert len(project.workflows) == 1
        assert project.workflows[0].name == "Main"
        assert project.workflows[0].goal == "Test checkout end to end"

    def test_create_custom_workflow_name(self, store: ProjectStore) -> None:
        project = store.create(name="Shop", workflow_name="Checkout", workflow_goal="reach the cart")
        assert project.workflows[0].name == "Checkout"

    def test_get_missing_raises(self, store: ProjectStore) -> None:
        with pytest.raises(ProjectNotFoundError):
            store.get("nope")

    def test_list_sorted_by_updated_at_newest_first(self, store: ProjectStore) -> None:
        first = store.create(name="A", workflow_goal="a")
        second = store.create(name="B", workflow_goal="b")
        assert [p.id for p in store.list()] == [second.id, first.id]

    def test_list_empty_dir_returns_empty(self, tmp_path: Path) -> None:
        store = ProjectStore(tmp_path / "does-not-exist")
        assert store.list() == []

    def test_update_merges_fields_and_bumps_updated_at(self, store: ProjectStore) -> None:
        project = store.create(name="Checkout", workflow_goal="goal", app_package="com.old")
        updated = store.update(project.id, app_package="com.new")
        assert updated.app_package == "com.new"
        assert updated.name == "Checkout"  # untouched fields survive
        assert updated.updated_at >= project.updated_at
        assert store.get(project.id).app_package == "com.new"

    def test_delete_removes_project(self, store: ProjectStore) -> None:
        project = store.create(name="Checkout", workflow_goal="goal")
        store.delete(project.id)
        with pytest.raises(ProjectNotFoundError):
            store.get(project.id)

    def test_delete_missing_raises(self, store: ProjectStore) -> None:
        with pytest.raises(ProjectNotFoundError):
            store.delete("nope")

    def test_create_persists_credentials(self, store: ProjectStore) -> None:
        project = store.create(
            name="Checkout",
            workflow_goal="goal",
            credentials=[Credential(key="username", value="qa@example.com")],
        )
        assert store.get(project.id).credentials == [Credential(key="username", value="qa@example.com")]


class TestWorkflowCrud:
    def test_add_workflow_appends(self, store: ProjectStore) -> None:
        project = store.create(name="Shop", workflow_goal="checkout")
        updated = store.add_workflow(project.id, name="Onboarding", goal="first-run flow")
        assert [w.name for w in updated.workflows] == ["Main", "Onboarding"]
        assert store.get(project.id).workflows[1].goal == "first-run flow"

    def test_get_workflow_returns_project_and_workflow(self, store: ProjectStore) -> None:
        project = store.create(name="Shop", workflow_goal="checkout")
        workflow_id = project.workflows[0].id
        fetched_project, fetched_workflow = store.get_workflow(project.id, workflow_id)
        assert fetched_project.id == project.id
        assert fetched_workflow.id == workflow_id

    def test_get_workflow_missing_raises(self, store: ProjectStore) -> None:
        project = store.create(name="Shop", workflow_goal="checkout")
        with pytest.raises(WorkflowNotFoundError):
            store.get_workflow(project.id, "nope")

    def test_update_workflow_merges_fields(self, store: ProjectStore) -> None:
        project = store.create(name="Shop", workflow_goal="old goal")
        workflow_id = project.workflows[0].id
        updated = store.update_workflow(project.id, workflow_id, goal="new goal")
        assert updated.workflows[0].goal == "new goal"
        assert updated.workflows[0].name == "Main"  # untouched

    def test_update_workflow_missing_raises(self, store: ProjectStore) -> None:
        project = store.create(name="Shop", workflow_goal="goal")
        with pytest.raises(WorkflowNotFoundError):
            store.update_workflow(project.id, "nope", goal="x")

    def test_delete_workflow_removes_it(self, store: ProjectStore) -> None:
        project = store.create(name="Shop", workflow_goal="checkout")
        second = store.add_workflow(project.id, name="Onboarding", goal="first-run flow")
        onboarding_id = second.workflows[1].id
        updated = store.delete_workflow(project.id, onboarding_id)
        assert [w.name for w in updated.workflows] == ["Main"]

    def test_delete_workflow_missing_raises(self, store: ProjectStore) -> None:
        project = store.create(name="Shop", workflow_goal="goal")
        with pytest.raises(WorkflowNotFoundError):
            store.delete_workflow(project.id, "nope")

    def test_two_workflows_have_independent_memory(self, store: ProjectStore) -> None:
        project = store.create(name="Shop", workflow_goal="checkout")
        project = store.add_workflow(project.id, name="Onboarding", goal="first-run flow")
        checkout_id, onboarding_id = project.workflows[0].id, project.workflows[1].id

        store.append_run_record(
            project.id, checkout_id, RunRecord(run_id="r1", started_at=0.0, verdict=Verdict.PASS, summary="checkout ok")
        )
        final = store.get(project.id)
        checkout = next(w for w in final.workflows if w.id == checkout_id)
        onboarding = next(w for w in final.workflows if w.id == onboarding_id)
        assert [r.run_id for r in checkout.memory] == ["r1"]
        assert onboarding.memory == []


class TestRunMemory:
    def _record(self, run_id: str, verdict: Verdict = Verdict.PASS) -> RunRecord:
        return RunRecord(run_id=run_id, started_at=0.0, verdict=verdict, summary=f"summary for {run_id}")

    def test_append_run_record_grows_memory(self, store: ProjectStore) -> None:
        project = store.create(name="Checkout", workflow_goal="goal")
        workflow_id = project.workflows[0].id
        updated = store.append_run_record(project.id, workflow_id, self._record("run-1"))
        assert [r.run_id for r in updated.workflows[0].memory] == ["run-1"]
        assert [r.run_id for r in store.get(project.id).workflows[0].memory] == ["run-1"]

    def test_append_run_record_missing_workflow_raises(self, store: ProjectStore) -> None:
        project = store.create(name="Checkout", workflow_goal="goal")
        with pytest.raises(WorkflowNotFoundError):
            store.append_run_record(project.id, "nope", self._record("run-1"))

    def test_memory_capped_at_ten_keeping_most_recent(self, store: ProjectStore) -> None:
        project = store.create(name="Checkout", workflow_goal="goal")
        workflow_id = project.workflows[0].id
        for i in range(12):
            store.append_run_record(project.id, workflow_id, self._record(f"run-{i}"))
        final = store.get(project.id)
        assert len(final.workflows[0].memory) == 10
        assert [r.run_id for r in final.workflows[0].memory] == [f"run-{i}" for i in range(2, 12)]


class TestLegacyMigration:
    def test_pre_workflow_project_json_migrates_into_a_main_workflow(self, tmp_path: Path) -> None:
        projects_dir = tmp_path / "projects"
        projects_dir.mkdir()
        legacy = {
            "id": "abc123",
            "name": "Checkout",
            "long_term_goal": "Test checkout end to end",
            "app_package": "com.example.app",
            "instructions": "Use the staging build.",
            "credentials": [],
            "device_serial": None,
            "max_turns": None,
            "created_at": 100.0,
            "updated_at": 200.0,
            "memory": [
                {
                    "run_id": "run-1",
                    "started_at": 50.0,
                    "verdict": "pass",
                    "summary": "logged in",
                    "findings": [],
                    "notes": [],
                    "plan": [],
                }
            ],
        }
        (projects_dir / "abc123.json").write_text(json.dumps(legacy))

        store = ProjectStore(projects_dir)
        project = store.get("abc123")

        assert project.app_package == "com.example.app"
        assert len(project.workflows) == 1
        workflow = project.workflows[0]
        assert workflow.name == "Main"
        assert workflow.goal == "Test checkout end to end"
        assert workflow.instructions == "Use the staging build."
        assert [r.run_id for r in workflow.memory] == ["run-1"]

    def test_migration_is_persisted_back_to_disk(self, tmp_path: Path) -> None:
        projects_dir = tmp_path / "projects"
        projects_dir.mkdir()
        legacy = {
            "id": "abc123",
            "name": "Checkout",
            "long_term_goal": "goal",
            "app_package": "",
            "instructions": "",
            "credentials": [],
            "device_serial": None,
            "max_turns": None,
            "created_at": 100.0,
            "updated_at": 200.0,
            "memory": [],
        }
        path = projects_dir / "abc123.json"
        path.write_text(json.dumps(legacy))

        store = ProjectStore(projects_dir)
        store.get("abc123")  # triggers migration + rewrite

        on_disk = json.loads(path.read_text())
        assert "workflows" in on_disk
        assert "long_term_goal" not in on_disk


class TestRenderBrief:
    def test_fresh_workflow_only_has_mission(self, store: ProjectStore) -> None:
        project = store.create(name="Checkout", workflow_goal="Test checkout end to end")
        brief = render_brief(project, project.workflows[0])
        assert brief == "MISSION: Test checkout end to end"

    def test_includes_standing_instructions_when_present(self, store: ProjectStore) -> None:
        project = store.create(
            name="Checkout", workflow_goal="goal", workflow_instructions="Always test on the staging build."
        )
        brief = render_brief(project, project.workflows[0])
        assert "STANDING INSTRUCTIONS:\n  Always test on the staging build." in brief

    def test_omits_instructions_section_when_blank(self, store: ProjectStore) -> None:
        project = store.create(name="Checkout", workflow_goal="goal", workflow_instructions="   ")
        assert "STANDING INSTRUCTIONS" not in render_brief(project, project.workflows[0])

    def test_includes_credentials(self, store: ProjectStore) -> None:
        project = store.create(
            name="Checkout",
            workflow_goal="goal",
            credentials=[Credential(key="username", value="qa@example.com"), Credential(key="password", value="hunter2")],
        )
        brief = render_brief(project, project.workflows[0])
        assert "CREDENTIALS:\n  username: qa@example.com\n  password: hunter2" in brief

    def test_includes_prior_sessions_and_carried_over_plan(self, store: ProjectStore) -> None:
        project = store.create(name="Checkout", workflow_goal="goal")
        workflow_id = project.workflows[0].id
        project = store.append_run_record(
            project.id,
            workflow_id,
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
        brief = render_brief(project, project.workflows[0])
        assert "WHAT PREVIOUS SESSIONS ESTABLISHED:" in brief
        assert "[session 1, pass] Logged in and reached the cart" in brief
        assert "notes: cart icon is top-right, easy to miss" in brief
        assert "open findings: promo code field silently no-ops" in brief
        assert "CARRIED-OVER PLAN:\n  - [done] log in\n  - [blocked] apply promo code" in brief

    def test_no_carried_over_plan_section_when_latest_run_has_no_plan(self, store: ProjectStore) -> None:
        project = store.create(name="Checkout", workflow_goal="goal")
        workflow_id = project.workflows[0].id
        record = RunRecord(run_id="run-1", started_at=0.0, verdict=Verdict.PASS, summary="ok")
        project = store.append_run_record(project.id, workflow_id, record)
        assert "CARRIED-OVER PLAN" not in render_brief(project, project.workflows[0])


class TestAuditFields:
    def test_project_json_without_audit_fields_still_loads(self, tmp_path: Path) -> None:
        projects_dir = tmp_path / "projects"
        projects_dir.mkdir()
        old = {
            "id": "old1",
            "name": "Shop",
            "app_package": "com.shop",
            "credentials": [],
            "created_at": 1.0,
            "updated_at": 1.0,
            "workflows": [],
        }
        (projects_dir / "old1.json").write_text(json.dumps(old))
        project = ProjectStore(projects_dir).get("old1")
        assert project.design_rules == []
        assert project.avoid_labels == []

    def test_design_rules_and_avoid_labels_round_trip(self, store: ProjectStore) -> None:
        from visionagent.audit.models import CheckKind, DesignRule

        project = store.create(name="Shop", workflow_goal="g")
        rule = DesignRule(id="DS-BTN-01", title="Buttons 48dp", check=CheckKind.BUTTON_SIZE, params={"min_height_dp": 48})
        store.update(project.id, design_rules=[rule], avoid_labels=["Close account"])
        loaded = store.get(project.id)
        assert loaded.design_rules == [rule]
        assert loaded.avoid_labels == ["Close account"]
