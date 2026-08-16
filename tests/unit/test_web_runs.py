from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any, Self

import pytest

from visionagent.config import Settings
from visionagent.core.device import DeviceDriver
from visionagent.core.events import RunEvent
from visionagent.core.frames import FrameSource
from visionagent.core.models import ActionResult, DeviceInfo, NavKey, ScrollDirection, UiTree
from visionagent.core.runner import PreparedRun
from visionagent.core.session import AgentSession
from visionagent.llm.gemini_live import Turn
from visionagent.web.runs import (
    RunAlreadyActiveError,
    RunManager,
    RunNotFoundError,
    list_run_summaries,
)


class FakeDriver(DeviceDriver):
    platform = "fake"

    def info(self) -> DeviceInfo:
        return DeviceInfo(serial="fake-1", platform="fake", screen_width=1080, screen_height=2400)

    def ui_tree(self) -> UiTree:
        return UiTree(nodes=[])

    def screenshot(self) -> bytes:
        return b""

    def tap(self, x: int, y: int) -> ActionResult:
        return ActionResult(ok=True)

    def input_text(self, text: str) -> ActionResult:
        return ActionResult(ok=True)

    def swipe(self, x1: int, y1: int, x2: int, y2: int, duration_ms: int = 300) -> ActionResult:
        return ActionResult(ok=True)

    def scroll(self, direction: ScrollDirection, x: int, y: int) -> ActionResult:
        return ActionResult(ok=True)

    def press(self, key: NavKey) -> ActionResult:
        return ActionResult(ok=True)

    def list_packages(self) -> list[str]:
        return []

    def launch_app(self, package: str) -> ActionResult:
        return ActionResult(ok=True)

    def stop_app(self, package: str) -> ActionResult:
        return ActionResult(ok=True)

    def current_app(self) -> str:
        return ""


class FakeFrameSource(FrameSource):
    def capture(self) -> bytes:
        return b"frame"


class GatedClient:
    """Stands in for GeminiLiveClient. Calls `finish` immediately (so the
    session's outcome is decided) but blocks run_turn from returning until
    release() is called -- lets tests observe "a run is active" deterministically
    instead of racing a real background task to completion."""

    def __init__(self, verdict: str = "pass", summary: str = "ok") -> None:
        self._gate = asyncio.Event()
        self.verdict = verdict
        self.summary = summary

    def release(self) -> None:
        self._gate.set()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        return None

    async def send_goal(
        self, goal: str, frame: bytes, hierarchy_text: str, brief: str | None = None
    ) -> None:
        return None

    async def run_turn(
        self, on_tool_call: Callable, on_text_chunk: Callable[[str], None] | None = None
    ) -> Turn:
        await on_tool_call("finish", {"verdict": self.verdict, "summary": self.summary})
        await self._gate.wait()
        return Turn(text=self.summary, tool_calls=[])


def make_prepare_run(client: GatedClient) -> Callable[..., PreparedRun]:
    def _prepare(
        *,
        settings: Settings,
        api_key: str,
        device: str | None,
        app_package: str | None,
        max_turns: int | None,
        on_event: Any,
        project: Any = None,
    ) -> PreparedRun:
        driver = FakeDriver()
        session = AgentSession(
            driver=driver,
            frame_source=FakeFrameSource(),
            api_key=api_key,
            model=settings.model,
            client=client,
            on_event=on_event,
            settle_poll_interval_s=0.01,
            settle_max_wait_s=0.02,
        )
        return PreparedRun(session=session, driver=driver, serial=device or "fake-serial-1")

    return _prepare


@pytest.fixture
def settings(tmp_path) -> Settings:
    return Settings(runs_dir=str(tmp_path / "runs"))


class TestRunManagerLifecycle:
    async def test_start_returns_run_id_and_marks_active(self, settings: Settings) -> None:
        client = GatedClient()
        manager = RunManager(settings, api_key="x", prepare_run=make_prepare_run(client))

        run_id = await manager.start("goal", None, None, None)

        assert manager.active is not None
        assert manager.active.run_id == run_id
        assert manager.active.goal == "goal"

        task = manager.active.task
        client.release()
        await task

        assert manager.active is None

    async def test_second_start_while_active_raises_and_first_run_is_unaffected(
        self, settings: Settings
    ) -> None:
        client = GatedClient()
        manager = RunManager(settings, api_key="x", prepare_run=make_prepare_run(client))
        first_run_id = await manager.start("first goal", None, None, None)

        with pytest.raises(RunAlreadyActiveError):
            await manager.start("second goal", None, None, None)

        assert manager.active is not None
        assert manager.active.run_id == first_run_id  # unchanged by the rejected attempt

        task = manager.active.task
        client.release()
        await task

    async def test_get_active_raises_for_unknown_run_id(self, settings: Settings) -> None:
        manager = RunManager(settings, api_key="x")
        with pytest.raises(RunNotFoundError):
            manager.get_active("nonexistent-run-id")

    async def test_run_completion_persists_to_disk_and_clears_active(self, settings: Settings) -> None:
        client = GatedClient(verdict="pass", summary="worked")
        manager = RunManager(settings, api_key="x", prepare_run=make_prepare_run(client))
        run_id = await manager.start("goal", None, None, None)

        task = manager.active.task
        client.release()
        await task

        assert manager.active is None
        summaries = list_run_summaries(settings)
        assert len(summaries) == 1
        assert summaries[0]["run_id"] == run_id
        assert summaries[0]["status"] == "finished"
        assert summaries[0]["verdict"] == "pass"

    async def test_a_second_run_can_start_after_the_first_finishes(self, settings: Settings) -> None:
        first_client = GatedClient()
        manager = RunManager(settings, api_key="x", prepare_run=make_prepare_run(first_client))
        await manager.start("first", None, None, None)
        task = manager.active.task
        first_client.release()
        await task

        second_client = GatedClient()
        manager._prepare_run = make_prepare_run(second_client)  # swap fake for the next run
        second_run_id = await manager.start("second", None, None, None)

        assert manager.active is not None
        assert manager.active.run_id == second_run_id
        task = manager.active.task
        second_client.release()
        await task


class TestEventBusIntegration:
    async def test_events_published_during_run_reach_a_live_subscriber(self, settings: Settings) -> None:
        client = GatedClient()
        manager = RunManager(settings, api_key="x", prepare_run=make_prepare_run(client))
        run_id = await manager.start("goal", None, None, None)
        queue = manager.get_active(run_id).bus.subscribe()
        # start() only schedules the background task; give it a tick to run
        # up to its first real suspension point (the gate) before asserting.
        await asyncio.sleep(0)

        collected: list[RunEvent] = []
        while not queue.empty():
            collected.append(queue.get_nowait())

        types = [e.type.value for e in collected]
        assert "run_started" in types
        assert "tool_call_started" in types  # the "finish" call GatedClient makes immediately

        task = manager.active.task
        client.release()
        await task

    async def test_bus_sends_none_sentinel_to_subscriber_after_run_finishes(
        self, settings: Settings
    ) -> None:
        client = GatedClient()
        manager = RunManager(settings, api_key="x", prepare_run=make_prepare_run(client))
        run_id = await manager.start("goal", None, None, None)
        queue = manager.get_active(run_id).bus.subscribe()

        task = manager.active.task
        client.release()
        await task

        # drain everything queued; the final item must be the sentinel
        received: list[RunEvent | None] = []
        while True:
            item = queue.get_nowait()
            received.append(item)
            if item is None:
                break
        assert received[-1] is None


class TestListRunSummaries:
    def test_empty_runs_dir_returns_empty_list(self, settings: Settings) -> None:
        assert list_run_summaries(settings) == []

    async def test_multiple_finished_runs_sorted_newest_first(self, settings: Settings) -> None:
        for i, (verdict, delay) in enumerate([("pass", 0), ("fail", 0)]):
            client = GatedClient(verdict=verdict, summary=f"run {i}")
            manager = RunManager(settings, api_key="x", prepare_run=make_prepare_run(client))
            await manager.start(f"goal {i}", None, None, None)
            task = manager.active.task
            client.release()
            await task

        summaries = list_run_summaries(settings)
        assert len(summaries) == 2
        assert summaries[0]["started_at"] >= summaries[1]["started_at"]
        assert {s["verdict"] for s in summaries} == {"pass", "fail"}
