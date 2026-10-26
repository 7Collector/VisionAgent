from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from tests.unit.test_web_runs import FakeDriver
from visionagent.audit.models import AppMap, AuditConfig, AuditReport, DesignRule
from visionagent.config import GeminiSettings, Settings
from visionagent.core.events import RunEventType
from visionagent.core.projects import Credential, ProjectStore
from visionagent.core.runner import PreparedAudit
from visionagent.web.audits import (
    AuditBusyError,
    AuditManager,
    AuditNotFoundError,
    AuditRequest,
    list_audit_summaries,
    read_audit,
)

# Same rule as test_web_runs.py: fake the device/model boundary (prepare_audit,
# make_vision, run_audit), keep AuditManager's own logic real. GatedAudit
# blocks run_audit until release(), so "an audit is running" is a
# deterministic state rather than a race against a background task.


class ProbeDriver(FakeDriver):
    def __init__(self) -> None:
        self.probe_started = 0
        self.probe_stopped = 0

    def start_probe(self) -> bool:
        self.probe_started += 1
        return True

    def stop_probe(self) -> None:
        self.probe_stopped += 1


class GatedAudit:
    def __init__(self, *, fail: Exception | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self.gate = asyncio.Event()
        self.fail = fail

    def release(self) -> None:
        self.gate.set()

    async def __call__(self, **kwargs: Any) -> AuditReport:
        self.calls.append(kwargs)
        kwargs["on_progress"]("new screen s001: Home")
        await self.gate.wait()
        if self.fail:
            raise self.fail
        config: AuditConfig = kwargs["config"]
        report = AuditReport(
            audit_id=kwargs["audit_id"],
            project_id=kwargs["project_id"],
            package=config.package,
            config=config,
            started_at=1.0,
            finished_at=2.0,
            app_map=AppMap(package=config.package),
        )
        audit_dir: Path = kwargs["audit_dir"]
        audit_dir.mkdir(parents=True, exist_ok=True)
        (audit_dir / "audit.json").write_text(report.model_dump_json())
        return report


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(audits_dir=str(tmp_path / "audits"), projects_dir=str(tmp_path / "projects"))


def make_manager(settings: Settings, gated: GatedAudit, driver: ProbeDriver, **kwargs: Any) -> AuditManager:
    def prepare(settings_: Settings, device: str | None, app: str | None, project: Any) -> PreparedAudit:
        return PreparedAudit(driver=driver, serial="dev-1", package=app or project.app_package)  # type: ignore[arg-type]

    return AuditManager(
        settings,
        GeminiSettings(gemini_api_key="", openai_api_key=""),
        project_store=ProjectStore(settings.projects_dir),
        prepare_audit=prepare,
        make_vision=lambda model_id, **kw: f"vision:{model_id}",  # type: ignore[arg-type,return-value]
        run_audit_fn=gated,
        **kwargs,
    )


async def _settle(handle: Any) -> None:
    assert handle.task is not None
    await asyncio.wait_for(handle.task, timeout=2)


async def test_audit_lifecycle(settings: Settings) -> None:
    gated, driver = GatedAudit(), ProbeDriver()
    manager = make_manager(settings, gated, driver)
    handle = await manager.start(AuditRequest(app="com.example.app", judge_model="", max_actions=60))
    queue = handle.bus.subscribe()
    await asyncio.sleep(0)

    assert manager.live_summary()["status"] == "running"  # type: ignore[index]
    with pytest.raises(AuditBusyError):
        await manager.start(AuditRequest(app="com.example.app"))

    gated.release()
    await _settle(handle)
    assert manager.active is None
    assert driver.probe_started == 1 and driver.probe_stopped == 1
    config: AuditConfig = gated.calls[0]["config"]
    assert config.max_actions == 60
    assert config.judge_model is None and gated.calls[0]["judge_vision"] is None

    events = []
    while (event := queue.get_nowait()) is not None:
        events.append(event)
    assert events[0].type == RunEventType.RUN_STARTED
    assert any(e.type == RunEventType.MODEL_TEXT and "new screen" in e.data["text"] for e in events)
    assert events[-1].type == RunEventType.RUN_FINISHED and events[-1].data["status"] == "finished"

    summaries = list_audit_summaries(settings)
    assert [s["audit_id"] for s in summaries] == [handle.audit_id]
    assert read_audit(settings, handle.audit_id)["package"] == "com.example.app"


async def test_project_supplies_rules_avoid_labels_and_credentials(settings: Settings) -> None:
    gated, driver = GatedAudit(), ProbeDriver()
    manager = make_manager(settings, gated, driver)
    store = ProjectStore(settings.projects_dir)
    project = store.create(name="P", app_package="com.example.app", workflow_goal="g")
    store.update(
        project.id,
        design_rules=[DesignRule(id="TEAM-01", title="One primary button")],
        avoid_labels=["Reset progress"],
        credentials=[Credential(key="password", value="hunter2")],
    )
    handle = await manager.start(AuditRequest(project_id=project.id))
    gated.release()
    await _settle(handle)

    call = gated.calls[0]
    assert call["config"].package == "com.example.app"
    assert [r.id for r in call["rules"]] == ["TEAM-01"]
    assert "Reset progress" in call["config"].avoid_labels
    assert call["credentials"] == {"password": "hunter2"}
    assert call["project_id"] == project.id
    assert call["judge_vision"] == f"vision:{settings.judge_model}"


async def test_failure_is_reported_and_probe_stopped(settings: Settings) -> None:
    gated, driver = GatedAudit(fail=RuntimeError("device unplugged")), ProbeDriver()
    manager = make_manager(settings, gated, driver)
    handle = await manager.start(AuditRequest(app="com.example.app", judge_model=""))
    queue = handle.bus.subscribe()
    gated.release()
    await _settle(handle)
    events = []
    while (event := queue.get_nowait()) is not None:
        events.append(event)
    assert events[-1].data == {"status": "failed", "error": "device unplugged", "audit_id": handle.audit_id}
    assert driver.probe_stopped == 1
    assert manager.active is None


async def test_cancel(settings: Settings) -> None:
    gated, driver = GatedAudit(), ProbeDriver()
    manager = make_manager(settings, gated, driver)
    handle = await manager.start(AuditRequest(app="com.example.app", judge_model=""))
    await asyncio.sleep(0)
    manager.cancel(handle.audit_id)
    await _settle(handle)
    assert driver.probe_stopped == 1
    with pytest.raises(AuditNotFoundError):
        manager.cancel(handle.audit_id)


async def test_refuses_device_busy_with_a_run(settings: Settings) -> None:
    gated, driver = GatedAudit(), ProbeDriver()
    manager = make_manager(settings, gated, driver, is_device_busy=lambda serial: serial == "dev-1")
    with pytest.raises(AuditBusyError):
        await manager.start(AuditRequest(app="com.example.app", judge_model=""))
    assert manager.active is None and gated.calls == []


@pytest.mark.parametrize("audit_id", ["../etc", "a/b", "", "x" * 65])
def test_read_audit_rejects_path_tricks(settings: Settings, audit_id: str) -> None:
    with pytest.raises(AuditNotFoundError):
        read_audit(settings, audit_id)


def test_summary_counts_and_skips_unreadable(settings: Settings) -> None:
    root = Path(settings.audits_dir)
    (root / "bad").mkdir(parents=True)
    (root / "bad" / "audit.json").write_text("{not json")
    (root / "good").mkdir()
    (root / "good" / "audit.json").write_text(
        json.dumps(
            {
                "audit_id": "good",
                "package": "com.x",
                "started_at": 5,
                "finished_at": 9,
                "findings": [{"severity": "high"}, {"severity": "low"}, {"severity": "low"}],
                "conditions": [{"condition": "default", "status": "aborted"}],
                "app_map": {"screens": [{}, {}], "transitions": [{}]},
            }
        )
    )
    [summary] = list_audit_summaries(settings)
    assert summary["severity_counts"] == {"critical": 0, "high": 1, "medium": 0, "low": 2}
    assert summary["status"] == "aborted"
    assert (summary["screens"], summary["transitions"], summary["findings"]) == (2, 1, 3)
