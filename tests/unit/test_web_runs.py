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
from visionagent.llm.gemini import Turn
from visionagent.web.runs import (
    CannotCancelRunningRunError,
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


def fake_discover_device(adb_path: str, requested_serial: str | None) -> str:
    """Stands in for core.runner.discover_device -- avoids a real `adb
    devices` subprocess call in tests. Echoes back whatever serial was
    requested (or a fixed default for the no-device-specified case), so tests
    can route different runs to different "devices" just by varying the
    `device` argument to manager.start()."""
    return requested_serial or "fake-serial-1"


class GatedClient:
    """Stands in for GeminiClient. Calls `finish` immediately (so the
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
        self,
        on_tool_call: Callable,
        on_text_chunk: Callable[[str], None] | None = None,
        drain_messages: Callable[[], list[str]] | None = None,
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
        workflow: Any = None,
        message_queue: Any = None,
        model_override: str | None = None,
    ) -> PreparedRun:
        driver = FakeDriver()
        session = AgentSession(
            driver=driver,
            frame_source=FakeFrameSource(),
            api_key=api_key,
            model=model_override or settings.model,
            client=client,
            on_event=on_event,
            settle_poll_interval_s=0.01,
            settle_max_wait_s=0.02,
            message_queue=message_queue,
        )
        return PreparedRun(session=session, driver=driver, serial=device or "fake-serial-1")

    return _prepare


def make_manager(settings: Settings, client: GatedClient) -> RunManager:
    return RunManager(
        settings, api_key="x", prepare_run=make_prepare_run(client), discover_device=fake_discover_device
    )


@pytest.fixture
def settings(tmp_path) -> Settings:
    return Settings(runs_dir=str(tmp_path / "runs"))


class TestRunManagerLifecycle:
    async def test_start_returns_run_id_and_marks_running(self, settings: Settings) -> None:
        client = GatedClient()
        manager = make_manager(settings, client)

        handle = await manager.start("goal", None, None, None)

        assert handle.status == "running"
        assert manager.get_live(handle.run_id).goal == "goal"

        task = handle.task
        client.release()
        await task

        with pytest.raises(RunNotFoundError):
            manager.get_live(handle.run_id)

    async def test_get_live_raises_for_unknown_run_id(self, settings: Settings) -> None:
        manager = RunManager(settings, api_key="x", discover_device=fake_discover_device)
        with pytest.raises(RunNotFoundError):
            manager.get_live("nonexistent-run-id")

    async def test_run_completion_persists_to_disk_and_clears_it(self, settings: Settings) -> None:
        client = GatedClient(verdict="pass", summary="worked")
        manager = make_manager(settings, client)
        handle = await manager.start("goal", None, None, None)

        task = handle.task
        client.release()
        await task

        assert manager.list_live() == []
        summaries = list_run_summaries(settings)
        assert len(summaries) == 1
        assert summaries[0]["run_id"] == handle.run_id
        assert summaries[0]["status"] == "finished"
        assert summaries[0]["verdict"] == "pass"

    async def test_a_second_run_can_start_after_the_first_finishes(self, settings: Settings) -> None:
        first_client = GatedClient()
        manager = make_manager(settings, first_client)
        first = await manager.start("first", None, None, None)
        first_client.release()
        await first.task

        second_client = GatedClient()
        manager._prepare_run = make_prepare_run(second_client)  # swap fake for the next run
        second = await manager.start("second", None, None, None)

        assert second.status == "running"
        second_client.release()
        await second.task


class TestPerDeviceLockAndQueue:
    async def test_two_runs_on_different_devices_run_in_parallel(self, settings: Settings) -> None:
        client_a, client_b = GatedClient(), GatedClient()
        manager = RunManager(settings, api_key="x", discover_device=fake_discover_device)

        manager._prepare_run = make_prepare_run(client_a)
        handle_a = await manager.start("goal a", "serial-a", None, None)
        manager._prepare_run = make_prepare_run(client_b)
        handle_b = await manager.start("goal b", "serial-b", None, None)

        assert handle_a.status == "running"
        assert handle_b.status == "running"  # not queued behind A -- different device

        client_a.release()
        client_b.release()
        await handle_a.task
        await handle_b.task

    async def test_second_run_on_same_device_is_queued_not_rejected(self, settings: Settings) -> None:
        first_client = GatedClient()
        manager = make_manager(settings, first_client)
        first = await manager.start("first", "serial-a", None, None)

        second_client = GatedClient()
        manager._prepare_run = make_prepare_run(second_client)
        second = await manager.start("second", "serial-a", None, None)

        assert first.status == "running"
        assert second.status == "queued"
        assert manager.queue_position(second.run_id) == 1
        assert manager.get_live(second.run_id).goal == "second"  # identity preserved while waiting

        first_client.release()
        await first.task  # finishing promotes the queued run

        promoted = manager.get_live(second.run_id)
        assert promoted.status == "running"
        assert manager.queue_position(second.run_id) is None

        second_client.release()
        await promoted.task

    async def test_third_run_on_a_busy_device_queues_behind_the_second(self, settings: Settings) -> None:
        first_client = GatedClient()
        manager = make_manager(settings, first_client)
        first = await manager.start("first", "serial-a", None, None)

        second_client = GatedClient()
        manager._prepare_run = make_prepare_run(second_client)
        second = await manager.start("second", "serial-a", None, None)

        third_client = GatedClient()
        third = await manager.start("third", "serial-a", None, None)

        assert first.status == "running"
        assert second.status == "queued"
        assert third.status == "queued"
        assert manager.queue_position(second.run_id) == 1
        assert manager.queue_position(third.run_id) == 2

        first_client.release()
        await first.task

        assert manager.get_live(second.run_id).status == "running"
        assert manager.queue_position(third.run_id) == 1

        manager._prepare_run = make_prepare_run(third_client)
        second_client.release()
        await manager.get_live(second.run_id).task

        assert manager.get_live(third.run_id).status == "running"
        third_client.release()
        await manager.get_live(third.run_id).task

    async def test_cancel_removes_a_queued_run(self, settings: Settings) -> None:
        first_client = GatedClient()
        manager = make_manager(settings, first_client)
        first = await manager.start("first", "serial-a", None, None)
        second = await manager.start("second", "serial-a", None, None)

        manager.cancel(second.run_id)

        with pytest.raises(RunNotFoundError):
            manager.get_live(second.run_id)
        assert manager.queue_position(second.run_id) is None

        first_client.release()
        await first.task
        assert manager.list_live() == []  # cancelled run never got promoted

    async def test_cancel_a_running_run_raises(self, settings: Settings) -> None:
        client = GatedClient()
        manager = make_manager(settings, client)
        handle = await manager.start("goal", "serial-a", None, None)

        with pytest.raises(CannotCancelRunningRunError):
            manager.cancel(handle.run_id)

        client.release()
        await handle.task

    async def test_cancel_unknown_run_raises(self, settings: Settings) -> None:
        manager = RunManager(settings, api_key="x", discover_device=fake_discover_device)
        with pytest.raises(RunNotFoundError):
            manager.cancel("nope")


class TestEventBusIntegration:
    async def test_events_published_during_run_reach_a_live_subscriber(self, settings: Settings) -> None:
        client = GatedClient()
        manager = make_manager(settings, client)
        handle = await manager.start("goal", None, None, None)
        queue = manager.get_live(handle.run_id).bus.subscribe()
        # start() only schedules the background task; give it time to run up to
        # its first real suspension point (the gate). The settle+capture now
        # uses run_in_executor, so a single sleep(0) tick isn't enough --
        # use a small real sleep to let the thread pool hop complete.
        await asyncio.sleep(0.1)

        collected: list[RunEvent] = []
        while not queue.empty():
            collected.append(queue.get_nowait())

        types = [e.type.value for e in collected]
        assert "run_started" in types
        assert "tool_call_started" in types  # the "finish" call GatedClient makes immediately

        client.release()
        await handle.task

    async def test_bus_sends_none_sentinel_to_subscriber_after_run_finishes(
        self, settings: Settings
    ) -> None:
        client = GatedClient()
        manager = make_manager(settings, client)
        handle = await manager.start("goal", None, None, None)
        queue = manager.get_live(handle.run_id).bus.subscribe()

        client.release()
        await handle.task

        # drain everything queued; the final item must be the sentinel
        received: list[RunEvent | None] = []
        while True:
            item = queue.get_nowait()
            received.append(item)
            if item is None:
                break
        assert received[-1] is None

    async def test_queued_run_bus_is_subscribable_before_promotion(self, settings: Settings) -> None:
        """A client can open the events WS the moment a run is created, even
        while it's still queued -- it just stays quiet until promoted."""
        first_client = GatedClient()
        manager = make_manager(settings, first_client)
        first = await manager.start("first", "serial-a", None, None)
        second = await manager.start("second", "serial-a", None, None)

        queue = manager.get_live(second.run_id).bus.subscribe()
        assert queue.empty()  # nothing published yet -- still queued

        first_client.release()
        await first.task


class TestSendMessage:
    async def test_send_message_queues_it_and_publishes_a_user_message_event(self, settings: Settings) -> None:
        client = GatedClient()
        manager = make_manager(settings, client)
        handle = await manager.start("goal", None, None, None)
        queue = manager.get_live(handle.run_id).bus.subscribe()

        manager.send_message(handle.run_id, "hello agent")

        assert handle.message_queue.get_nowait() == "hello agent"
        collected: list[RunEvent] = []
        while not queue.empty():
            collected.append(queue.get_nowait())
        user_messages = [e for e in collected if e.type.value == "user_message"]
        assert len(user_messages) == 1
        assert user_messages[0].data["text"] == "hello agent"

        client.release()
        await handle.task

    def test_send_message_on_unknown_run_raises(self, settings: Settings) -> None:
        client = GatedClient()
        manager = make_manager(settings, client)

        with pytest.raises(RunNotFoundError):
            manager.send_message("does-not-exist", "hi")


class TestListRunSummaries:
    def test_empty_runs_dir_returns_empty_list(self, settings: Settings) -> None:
        assert list_run_summaries(settings) == []

    async def test_multiple_finished_runs_sorted_newest_first(self, settings: Settings) -> None:
        for i, (verdict, delay) in enumerate([("pass", 0), ("fail", 0)]):
            client = GatedClient(verdict=verdict, summary=f"run {i}")
            manager = make_manager(settings, client)
            handle = await manager.start(f"goal {i}", None, None, None)
            client.release()
            await handle.task

        summaries = list_run_summaries(settings)
        assert len(summaries) == 2
        assert summaries[0]["started_at"] >= summaries[1]["started_at"]
        assert {s["verdict"] for s in summaries} == {"pass", "fail"}
