from __future__ import annotations

from typing import Any

import pytest

from visionagent.core.device import DeviceDriver
from visionagent.core.models import (
    ActionResult,
    DeviceInfo,
    NavKey,
    Rect,
    ScrollDirection,
    UiNode,
    UiTree,
    Verdict,
)
from visionagent.core.projects import PlanStep
from visionagent.core.tools.registry import ToolContext, default_registry


class FakeDriver(DeviceDriver):
    platform = "fake"

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...]]] = []
        self.installed = ["com.example.app"]

    def info(self) -> DeviceInfo:
        return DeviceInfo(serial="fake", platform="fake", screen_width=1080, screen_height=2400)

    def ui_tree(self) -> UiTree:
        return UiTree(nodes=[])

    def screenshot(self) -> bytes:
        return b""

    def tap(self, x: int, y: int) -> ActionResult:
        self.calls.append(("tap", (x, y)))
        return ActionResult(ok=True)

    def input_text(self, text: str) -> ActionResult:
        self.calls.append(("input_text", (text,)))
        return ActionResult(ok=True)

    def swipe(self, x1: int, y1: int, x2: int, y2: int, duration_ms: int = 300) -> ActionResult:
        self.calls.append(("swipe", (x1, y1, x2, y2, duration_ms)))
        return ActionResult(ok=True)

    def scroll(self, direction: ScrollDirection, x: int, y: int) -> ActionResult:
        self.calls.append(("scroll", (direction, x, y)))
        return ActionResult(ok=True)

    def press(self, key: NavKey) -> ActionResult:
        self.calls.append(("press", (key,)))
        return ActionResult(ok=True)

    def list_packages(self) -> list[str]:
        return self.installed

    def launch_app(self, package: str) -> ActionResult:
        self.calls.append(("launch_app", (package,)))
        return ActionResult(ok=True)

    def stop_app(self, package: str) -> ActionResult:
        self.calls.append(("stop_app", (package,)))
        return ActionResult(ok=True)

    def current_app(self) -> str:
        return "com.example.app"


def make_tree() -> UiTree:
    return UiTree(
        nodes=[
            UiNode(
                element_id=1,
                class_name="android.widget.Button",
                text="Sign in",
                bounds=Rect(left=40, top=600, right=1040, bottom=700),
                clickable=True,
            ),
            UiNode(
                element_id=2,
                class_name="android.widget.EditText",
                resource_id="email",
                bounds=Rect(left=40, top=320, right=1040, bottom=420),
                editable=True,
            ),
        ]
    )


@pytest.fixture
def driver() -> FakeDriver:
    return FakeDriver()


@pytest.fixture
def ctx(driver: FakeDriver) -> ToolContext:
    return ToolContext(driver=driver, tree=make_tree(), findings=[], finished=[], notes=[], plan=[])


class TestRegistry:
    def test_default_registry_has_no_name_collisions(self) -> None:
        registry = default_registry()
        names = [d["name"] for d in registry.declarations()]
        assert len(names) == len(set(names))
        assert {"tap", "input_text", "scroll", "scroll_to_end", "press_key", "get_ui_hierarchy",
                "list_packages", "launch_app", "stop_app", "restart_app",
                "report_finding", "finish", "update_plan", "remember"} <= set(names)

    def test_dispatch_unknown_tool_returns_error_not_raise(self, ctx: ToolContext) -> None:
        registry = default_registry()
        result = registry.dispatch("nonexistent_tool", {}, ctx)
        assert not result.ok

    def test_dispatch_catches_handler_exceptions(self, ctx: ToolContext) -> None:
        registry = default_registry()
        # missing required "package" arg raises KeyError inside the launch_app handler
        result = registry.dispatch("launch_app", {}, ctx)
        assert not result.ok


class TestInteractionTools:
    def test_tap_by_element_id_resolves_to_center(self, driver: FakeDriver, ctx: ToolContext) -> None:
        registry = default_registry()
        result = registry.dispatch("tap", {"element_id": 1}, ctx)
        assert result.ok
        assert driver.calls == [("tap", (540, 650))]

    def test_tap_unknown_element_id_fails_without_touching_driver(
        self, driver: FakeDriver, ctx: ToolContext
    ) -> None:
        registry = default_registry()
        result = registry.dispatch("tap", {"element_id": 999}, ctx)
        assert not result.ok
        assert driver.calls == []

    def test_tap_falls_back_to_raw_xy(self, driver: FakeDriver, ctx: ToolContext) -> None:
        registry = default_registry()
        result = registry.dispatch("tap", {"x": 10, "y": 20}, ctx)
        assert result.ok
        assert driver.calls == [("tap", (10, 20))]

    def test_input_text_focuses_element_then_types(self, driver: FakeDriver, ctx: ToolContext) -> None:
        registry = default_registry()
        result = registry.dispatch("input_text", {"element_id": 2, "text": "hi"}, ctx)
        assert result.ok
        assert driver.calls == [("tap", (540, 370)), ("input_text", ("hi",))]

    def test_scroll_invalid_direction_rejected(self, ctx: ToolContext) -> None:
        registry = default_registry()
        result = registry.dispatch("scroll", {"direction": "diagonal"}, ctx)
        assert not result.ok

    def test_scroll_to_end_invalid_direction_rejected(self, ctx: ToolContext) -> None:
        registry = default_registry()
        result = registry.dispatch("scroll_to_end", {"direction": "diagonal"}, ctx)
        assert not result.ok

    def test_scroll_to_end_stops_once_hierarchy_stabilizes(self, ctx: ToolContext) -> None:
        # ui_tree() returns the same constant tree on every read, so the very
        # first settled read already differs from ctx.tree (from make_tree())
        # once, then repeats -- scroll_to_end should stop after 2 scrolls.
        driver = FakeDriver()
        ctx.driver = driver
        registry = default_registry()
        result = registry.dispatch("scroll_to_end", {"direction": "down"}, ctx)
        assert result.ok
        assert "reached the end" in result.message
        assert [c for c in driver.calls if c[0] == "scroll"] == [
            ("scroll", (ScrollDirection.DOWN, 540, 1200)),
            ("scroll", (ScrollDirection.DOWN, 540, 1200)),
        ]

    def test_scroll_to_end_hits_safety_cap_when_content_never_stabilizes(
        self, ctx: ToolContext
    ) -> None:
        class EverChangingDriver(FakeDriver):
            """ui_tree() advances to a new, distinct hierarchy every *pair* of
            reads, so each wait_for_settle() call converges immediately but
            never repeats across scroll_to_end's own iterations."""

            def __init__(self) -> None:
                super().__init__()
                self._reads = 0

            def ui_tree(self) -> UiTree:
                stage = self._reads // 2
                self._reads += 1
                return UiTree(
                    nodes=[
                        UiNode(
                            element_id=1,
                            class_name="x",
                            text=f"stage-{stage}",
                            bounds=Rect(left=0, top=0, right=1, bottom=1),
                        )
                    ]
                )

        driver = EverChangingDriver()
        ctx.driver = driver
        registry = default_registry()
        result = registry.dispatch("scroll_to_end", {"direction": "down"}, ctx)
        assert result.ok
        assert "safety cap" in result.message
        assert len([c for c in driver.calls if c[0] == "scroll"]) == 12

    def test_press_key_invalid_key_rejected(self, ctx: ToolContext) -> None:
        registry = default_registry()
        result = registry.dispatch("press_key", {"key": "REBOOT"}, ctx)
        assert not result.ok

    def test_get_ui_hierarchy_renders_tree(self, ctx: ToolContext) -> None:
        registry = default_registry()
        result = registry.dispatch("get_ui_hierarchy", {}, ctx)
        assert result.ok
        assert "Sign in" in result.message


class TestAppTools:
    def test_restart_app_stops_then_launches(self, driver: FakeDriver, ctx: ToolContext) -> None:
        registry = default_registry()
        result = registry.dispatch("restart_app", {"package": "com.example.app"}, ctx)
        assert result.ok
        assert driver.calls == [
            ("stop_app", ("com.example.app",)),
            ("launch_app", ("com.example.app",)),
        ]


class TestControlTools:
    def test_report_finding_appends_without_finishing(self, ctx: ToolContext) -> None:
        registry = default_registry()
        result = registry.dispatch(
            "report_finding", {"severity": "high", "summary": "crash on submit"}, ctx
        )
        assert result.ok
        assert len(ctx.findings) == 1
        assert ctx.findings[0].summary == "crash on submit"
        assert ctx.finished == []

    def test_finish_records_outcome(self, ctx: ToolContext) -> None:
        registry = default_registry()
        result = registry.dispatch(
            "finish", {"verdict": "pass", "summary": "all good"}, ctx
        )
        assert result.ok
        assert len(ctx.finished) == 1
        assert ctx.finished[0].verdict == Verdict.PASS

    def test_update_plan_replaces_steps(self, ctx: ToolContext) -> None:
        registry = default_registry()
        ctx.plan.append(PlanStep(description="stale", status="done"))
        result = registry.dispatch(
            "update_plan",
            {
                "steps": [
                    {"description": "log in", "status": "done"},
                    {"description": "check profile screen", "status": "active"},
                ]
            },
            ctx,
        )
        assert result.ok
        assert [s.description for s in ctx.plan] == ["log in", "check profile screen"]
        assert ctx.plan[1].status == "active"

    def test_remember_appends_note(self, ctx: ToolContext) -> None:
        registry = default_registry()
        result = registry.dispatch("remember", {"note": "settings needs two scrolls"}, ctx)
        assert result.ok
        assert ctx.notes == ["settings needs two scrolls"]
