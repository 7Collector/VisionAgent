from __future__ import annotations

import io

from PIL import Image, ImageDraw

from visionagent.audit.transition import capture_transition, observe_screen, thin_frames
from visionagent.core.device import DeviceDriver
from visionagent.core.models import (
    ActionResult,
    DeviceInfo,
    NavKey,
    Rect,
    ScrollDirection,
    UiNode,
    UiTree,
)


def frame(color: tuple[int, int, int], *, block_y: int | None = None, clock_tick: int = 0,
          fmt: str = "PNG", size: tuple[int, int] = (120, 240)) -> bytes:
    img = Image.new("RGB", size, color)
    draw = ImageDraw.Draw(img)
    if block_y is not None:
        draw.rectangle((0, block_y, size[0], block_y + 40), fill=(255, 255, 255))
    # Status bar (top 4%): a ticking clock that must not count as change.
    draw.rectangle((0, 0, size[0] - 1, int(size[1] * 0.03)), fill=((clock_tick * 53) % 256, 0, 0))
    buf = io.BytesIO()
    img.save(buf, format=fmt, quality=90)
    return buf.getvalue()


class Clock:
    def __init__(self) -> None:
        self.t = 100.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.t

    def sleep(self, dt: float) -> None:
        self.sleeps.append(dt)
        self.t += dt


class ScriptedDriver(DeviceDriver):
    """screenshot() returns scripted frames in order, then repeats the last."""

    platform = "fake"

    def __init__(self, frames: list[bytes], clock: Clock, frame_cost_s: float = 0.1) -> None:
        self.frames = frames
        self.clock = clock
        self.cost = frame_cost_s
        self.shots = 0
        self.tree_calls = 0
        self.tapped: list[tuple[int, int]] = []

    def info(self) -> DeviceInfo:
        return DeviceInfo(serial="f", platform="fake", screen_width=120, screen_height=240)

    def ui_tree(self) -> UiTree:
        self.tree_calls += 1
        return UiTree(nodes=[UiNode(element_id=1, class_name="X", text="hi",
                                    bounds=Rect(left=0, top=0, right=1, bottom=1))])

    def screenshot(self) -> bytes:
        self.clock.t += self.cost
        img = self.frames[min(self.shots, len(self.frames) - 1)]
        self.shots += 1
        return img

    def tap(self, x: int, y: int) -> ActionResult:
        self.tapped.append((x, y))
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


def test_settles_after_animation_and_ignores_status_bar() -> None:
    clock = Clock()
    anim = [frame((20, 20, 80), block_y=y, clock_tick=i) for i, y in enumerate((40, 90, 140))]
    settled = [frame((20, 20, 80), clock_tick=10 + i) for i in range(10)]
    driver = ScriptedDriver(anim + settled, clock)
    cap = capture_transition(driver, lambda: driver.tap(5, 6), sleep=clock.sleep, clock=clock)

    assert driver.tapped == [(5, 6)]
    assert not cap.timed_out
    # 3 animation frames + first settled frame (a change) + 2 stable frames.
    assert len(cap.frames) == 6
    assert cap.settled_image == settled[2]
    assert cap.frame_times_ms == sorted(cap.frame_times_ms)
    assert cap.settle_ms == cap.frame_times_ms[3]
    assert driver.tree_calls == 1
    assert cap.tree.nodes[0].text == "hi"


def test_static_screen_settles_immediately() -> None:
    clock = Clock()
    driver = ScriptedDriver([frame((0, 100, 0), clock_tick=i) for i in range(5)], clock)
    cap = observe_screen(driver, sleep=clock.sleep, clock=clock)
    assert len(cap.frames) == 3
    assert cap.settle_ms == 0
    assert not cap.timed_out


def test_looping_animation_times_out_and_thins_frames() -> None:
    clock = Clock()
    frames = [frame((0, 0, 0), block_y=(i * 37) % 180) for i in range(200)]
    driver = ScriptedDriver(frames, clock, frame_cost_s=0.1)
    cap = capture_transition(driver, lambda: ActionResult(ok=True), max_wait_s=4.0, max_frames=12,
                             sleep=clock.sleep, clock=clock)
    assert cap.timed_out
    assert len(cap.frames) == 12
    assert cap.frames[0] == frames[0]
    assert cap.settled_image == frames[driver.shots - 1] == cap.frames[-1]
    assert cap.settle_ms >= 4000
    assert clock.t - 100.0 < 5.0


def test_failed_action_returns_single_frame() -> None:
    clock = Clock()
    driver = ScriptedDriver([frame((1, 2, 3))], clock)
    cap = capture_transition(driver, lambda: ActionResult(ok=False, message="nope"),
                             sleep=clock.sleep, clock=clock)
    assert not cap.result.ok
    assert len(cap.frames) == 1 and cap.settle_ms == 0
    assert driver.tree_calls == 1


def test_jpeg_frames_work() -> None:
    clock = Clock()
    frames = [frame((200, 10, 10), block_y=60, fmt="JPEG", size=(720, 1280))] + [
        frame((200, 10, 10), fmt="JPEG", size=(720, 1280), clock_tick=i) for i in range(5)
    ]
    driver = ScriptedDriver(frames, clock)
    cap = capture_transition(driver, lambda: ActionResult(ok=True), sleep=clock.sleep, clock=clock)
    assert not cap.timed_out
    assert len(cap.frames) == 4


def test_undecodable_frames_fall_back_to_byte_equality() -> None:
    clock = Clock()
    driver = ScriptedDriver([b"a", b"b", b"b", b"b"], clock)
    cap = capture_transition(driver, lambda: ActionResult(ok=True), sleep=clock.sleep, clock=clock)
    assert cap.frames == [b"a", b"b", b"b", b"b"]


def test_thin_frames_keeps_first_and_last() -> None:
    assert thin_frames(5, 12) == [0, 1, 2, 3, 4]
    picked = thin_frames(40, 12)
    assert len(picked) == 12 and picked[0] == 0 and picked[-1] == 39
    assert picked == sorted(set(picked))
